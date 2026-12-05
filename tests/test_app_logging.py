"""密集运行日志：周期快照、检测变化、异常节流。"""
from __future__ import annotations

import time

from guard.app import GuardApp
from guard.detect import Presence
from guard.machine import GuardMachine, MachineConfig
from guard.store import Store


def _bare_app(tmp_path) -> GuardApp:
    app = object.__new__(GuardApp)
    app.store = Store(tmp_path)
    app.machine = GuardMachine(MachineConfig(interval_sec=1800, window_sec=3600,
                                             absent_end_sec=90, lock_sec=600,
                                             mini_lock_sec=30, cycle_cap_sec=300))
    app._count_ready = True
    app._started_at = 0.0
    app._last_snapshot = 0.0
    app.paused = False
    app.suspended = False
    app.suspend_reason = ""
    app.gate_open = False
    app.overlay = None
    app._overlay_kind = ""
    app._overlay_building = False
    app._suppress_on = False
    app._suppress_count = 0
    app._lock_reentry_count = 0
    app.status_window_armed = True
    app.status_window_visible = False
    app._last_presence_key = None
    app._last_presence_state = None
    app._last_presence_at = 0.0
    app._presence_pending_key = None
    app._err_state = ("", 0.0, 0)
    return app


def _presence(**kw) -> Presence:
    base = dict(running=True, detected=True, has_window=True, counts=True,
                foreground=True, idle_sec=3.0, active=True,
                window_count=1, instances=1, window_hwnd=1234,
                reason="正常", title="Tabbit Browser - 示例")
    base.update(kw)
    return Presence(**base)


def _events(tmp_path, kind: str) -> list[dict]:
    return [e for e in Store(tmp_path).read_events() if e.get("type") == kind]


def test_snapshot_has_full_context_and_does_not_touch_summary(tmp_path):
    app = _bare_app(tmp_path)
    app.machine.tick(0.0, True)
    app.machine.tick(4.0, True)

    GuardApp._log_snapshot(app, 10.0, _presence(), lag=0.05, blocked=False)

    snaps = _events(tmp_path, "snapshot")
    assert len(snaps) == 1
    evt = snaps[0]
    assert evt["phase"] == "counting"
    assert evt["session_seconds"] == 4.0
    assert evt["active"] is True and evt["counts"] is True and evt["debounced"] is True
    assert evt["hwnd"] == 1234 and evt["idle_sec"] == 3.0
    assert evt["tick_lag_ms"] == 50.0
    assert evt["uptime"] == 10.0
    assert evt["interval_seconds"] == 1800.0
    # 快照只是诊断事件：不能进今日观看/打断统计
    assert app.store.summary().watched_sec == 0.0


def test_presence_change_logs_initial_and_throttles(tmp_path):
    app = _bare_app(tmp_path)
    first = _presence()
    hidden = _presence(foreground=False, counts=False, active=False,
                       reason="浏览器不在前台", window_hwnd=0)

    GuardApp._log_presence_change(app, 0.0, first)
    GuardApp._log_presence_change(app, 0.1, hidden)     # 1 秒内：被节流
    assert len(_events(tmp_path, "presence_change")) == 1
    assert app._presence_pending_key is not None        # 记下待补写的状态

    GuardApp._log_presence_change(app, 2.0, hidden)     # 过了节流窗：补写
    evs = _events(tmp_path, "presence_change")
    assert len(evs) == 2
    assert evs[0]["changed"] == ["initial"]
    assert "detected" in evs[1]["changed"] or "foreground" in evs[1]["changed"]
    assert evs[1]["foreground"] is False and evs[1]["reason"] == "浏览器不在前台"
    assert app._presence_pending_key is None


def test_error_is_throttled_and_counts_repeats(tmp_path):
    app = _bare_app(tmp_path)
    detail = "Traceback (most recent call last):\nValueError: boom"

    GuardApp._log_error(app, "tick", detail)
    GuardApp._log_error(app, "tick", detail)
    errs = _events(tmp_path, "error")
    assert len(errs) == 1

    # 模拟 30 秒后仍报同一个错：再写一条，并带上期间被压掉的次数
    app._err_state = ("tick:ValueError: boom", time.monotonic() - 31.0, 1)
    GuardApp._log_error(app, "tick", detail)
    errs = _events(tmp_path, "error")
    assert len(errs) == 2
    assert errs[1]["repeats"] == 1
