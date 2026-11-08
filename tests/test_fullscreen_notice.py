"""全屏提醒旁路：静音 Toast 留痕 + 可选提示音 + 退出全屏/解锁后补发可读 Toast。

三条路径都必须在真实逻辑里走通，且系统静音/通知被关时只记 ok=False，不许抛。
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

from guard import notify
from guard.app import GuardApp
from guard.config import Config
from guard.machine import GuardMachine, MachineConfig
from guard.store import Store


class _Overlay:
    host_pid = 9001

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def drain_events(self) -> list[dict]:
        return []

    def update_spec(self, spec: dict) -> None:
        pass


def _app(tmp_path: Path) -> GuardApp:
    cfg = Config()
    cfg = cfg.normalized()
    app = GuardApp(SimpleNamespace(after=lambda _ms, _fn: None), cfg, Store(tmp_path),
                   presence_source=object(), test_mode=True)
    app.machine = GuardMachine(MachineConfig(interval_sec=1200.0, window_sec=3600.0,
                                             absent_end_sec=90.0, lock_sec=300.0,
                                             cycle_cap_sec=300.0), now=0.0)
    app.overlay = _Overlay()
    app._overlay_kind = "interrupt"
    return app


def _events(tmp_path: Path) -> list[dict]:
    import json

    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue      # 后台线程正在追加，可能读到半行
    return out


def _wait_event(tmp_path: Path, pred, timeout: float = 2.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        evs = _events(tmp_path)
        if any(pred(e) for e in evs):
            return evs
        time.sleep(0.02)
    return _events(tmp_path)


def _wait_toasts(calls: list, timeout: float = 2.0) -> list:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not calls:
        time.sleep(0.02)
    return calls


def test_fullscreen_sends_silent_toast_and_beep(tmp_path, monkeypatch):
    """路径一：浏览器全屏 → 静音 Toast（silent=True）+ 提示音一声 + 记下欠账。"""
    toasts: list = []
    beeps: list = []
    monkeypatch.setattr(notify, "notification_state", lambda: notify.QUNS_BUSY)
    monkeypatch.setattr(notify, "send_toast",
                        lambda title, message, silent=True: toasts.append((title, message, silent)) or True)
    monkeypatch.setattr(notify, "play_alert_sound", lambda: beeps.append(1) or True)

    app = _app(tmp_path)
    app.machine.tick(0.0, True)
    for t in range(1, 1202, 60):
        app.machine.tick(float(t), True)

    app._on_interrupt_shown()

    assert app._remind_pending is not None
    assert app._remind_pending["mode"] == "fullscreen"
    _wait_toasts(toasts)
    assert len(toasts) == 1
    assert toasts[0][2] is True                      # 静音，只求进通知中心
    assert len(beeps) == 1                            # 提示音按默认开关响一声

    evs = _wait_event(tmp_path, lambda e: e["type"] == "reminder_toast"
                      and e.get("reason") == "suppressed"
                      and e.get("silent") is True and e.get("ok") is True)
    assert any(e["type"] == "reminder_suppressed" and e.get("mode") == "fullscreen"
               and e.get("qnus") == notify.QUNS_BUSY and e.get("beep") is True for e in evs)
    assert any(e["type"] == "reminder_beep" and e.get("ok") is True for e in evs)
    assert any(e["type"] == "reminder_toast" and e.get("reason") == "suppressed"
               and e.get("silent") is True and e.get("ok") is True for e in evs)


def test_beep_switch_off_still_leaves_trace(tmp_path, monkeypatch):
    """提示音开关关掉时：不响，但静音 Toast 照发、欠账照记。"""
    toasts: list = []
    beeps: list = []
    monkeypatch.setattr(notify, "notification_state", lambda: notify.QUNS_BUSY)
    monkeypatch.setattr(notify, "send_toast",
                        lambda title, message, silent=True: toasts.append((title, message, silent)) or True)
    monkeypatch.setattr(notify, "play_alert_sound", lambda: beeps.append(1) or True)

    app = _app(tmp_path)
    app.cfg = Config(fullscreen_beep=False).normalized()
    app._on_interrupt_shown()

    _wait_toasts(toasts)
    assert beeps == []
    assert len(toasts) == 1 and toasts[0][2] is True
    assert any(e["type"] == "reminder_suppressed" and e.get("beep") is False
               for e in _events(tmp_path))


def test_leaving_fullscreen_delivers_readable_toast(tmp_path, monkeypatch):
    """路径二：退出全屏 → 补发一条可读（非静音）Toast，正文带“刚才提醒过你”。"""
    toasts: list = []
    state = {"q": notify.QUNS_BUSY}
    monkeypatch.setattr(notify, "notification_state", lambda: state["q"])
    monkeypatch.setattr(notify, "play_alert_sound", lambda: True)
    monkeypatch.setattr(notify, "send_toast",
                        lambda title, message, silent=True: toasts.append((title, message, silent)) or True)

    app = _app(tmp_path)
    app.cfg = Config(fullscreen_beep=False).normalized()
    app._on_interrupt_shown()
    _wait_toasts(toasts)
    assert app._remind_pending is not None
    toasts.clear()

    state["q"] = notify.QUNS_ACCEPTS_NOTIFICATIONS          # 用户退出全屏
    app._remind_pending["at"] = time.monotonic() - 3.0
    app._fs_probe_at = 0.0
    app._tick_pending_reminder(time.monotonic())

    assert app._remind_pending is None
    _wait_toasts(toasts)
    assert len(toasts) == 1
    assert toasts[0][2] is False                            # 可读：不带 silent
    assert "刚才提醒过你" in toasts[0][1]
    evs = _wait_event(tmp_path, lambda e: e["type"] == "reminder_toast"
                      and e.get("reason") == "deferred:fullscreen_end")
    assert any(e["type"] == "reminder_delivered" and e.get("reason") == "fullscreen_end"
               and e.get("silent") is False for e in evs)
    assert any(e["type"] == "reminder_toast" and e.get("reason") == "deferred:fullscreen_end"
               and e.get("silent") is False for e in evs)


def test_lock_end_flushes_pending(tmp_path, monkeypatch):
    """禁看期解除也是补发时机（用户在全屏里点了“去学习”后关掉全屏）。"""
    toasts: list = []
    monkeypatch.setattr(notify, "notification_state", lambda: notify.QUNS_BUSY)
    monkeypatch.setattr(notify, "play_alert_sound", lambda: True)
    monkeypatch.setattr(notify, "send_toast",
                        lambda title, message, silent=True: toasts.append((title, message, silent)) or True)

    app = _app(tmp_path)
    app.cfg = Config(fullscreen_beep=False).normalized()
    app._on_interrupt_shown()
    _wait_toasts(toasts)
    toasts.clear()

    app._flush_pending_reminder("lock_end")

    _wait_toasts(toasts)
    assert app._remind_pending is None
    assert len(toasts) == 1 and toasts[0][2] is False
    assert "刚才提醒过你" in toasts[0][1]
    assert any(e["type"] == "reminder_delivered" and e.get("reason") == "lock_end"
               for e in _events(tmp_path))


def test_muted_system_does_not_raise(tmp_path, monkeypatch):
    """路径三：系统静音/无声卡 → 提示音返回 False、不抛；静音 Toast 仍然发出去。"""
    toasts: list = []

    def _muted() -> bool:
        raise RuntimeError("audio endpoint muted")

    monkeypatch.setattr(notify, "_message_beep", _muted)
    assert notify.play_alert_sound() is False               # 只返回 False，不抛

    monkeypatch.setattr(notify, "notification_state", lambda: notify.QUNS_BUSY)
    monkeypatch.setattr(notify, "send_toast",
                        lambda title, message, silent=True: toasts.append((title, message, silent)) or True)

    app = _app(tmp_path)
    app._on_interrupt_shown()                               # 不得抛出

    _wait_toasts(toasts)
    assert len(toasts) == 1 and toasts[0][2] is True
    evs = _wait_event(tmp_path, lambda e: e["type"] == "reminder_beep")
    assert any(e["type"] == "reminder_beep" and e.get("ok") is False for e in evs)


def test_toast_xml_silent_and_visible():
    xml_silent = notify.build_toast_xml("该休息啦～", "已经待了 20 分钟", silent=True)
    assert '<audio silent="true" />' in xml_silent
    assert 'duration="short"' in xml_silent
    xml_visible = notify.build_toast_xml("该休息啦～", "刚才提醒过你", silent=False)
    assert "<audio" not in xml_visible
    assert 'duration="long"' in xml_visible
    assert "刚才提醒过你" in xml_visible


def test_fullscreen_state_mapping():
    assert notify.fullscreen_from_state(notify.QUNS_BUSY) is True
    assert notify.fullscreen_from_state(notify.QUNS_RUNNING_D3D_FULL_SCREEN) is True
    assert notify.fullscreen_from_state(notify.QUNS_ACCEPTS_NOTIFICATIONS) is False
    assert notify.fullscreen_from_state(notify.QUNS_PRESENTATION_MODE) is False
    assert notify.fullscreen_from_state(None) is False
