"""短时集成用例：把「点我去学习 → 5 分钟内不可用」「6 分钟不报成 20 分钟」
「续期落记录且每周期最多 5 分钟」「开发者退出」「弹窗可关闭」跑成可复现的断言。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from guard import winutil
from guard.app import GuardApp
from guard.config import Config
from guard.machine import GuardMachine, MachineConfig, Phase
from guard.store import Store


class _Overlay:
    host_pid = 9001

    def __init__(self) -> None:
        self.closed = False
        self.specs: list[dict] = []

    def close(self) -> None:
        self.closed = True

    def drain_events(self) -> list[dict]:
        return []

    def update_spec(self, spec: dict) -> None:
        self.specs.append(spec)


def _machine() -> GuardMachine:
    """20 分钟 / 60 分钟窗口 / 5 分钟禁看 / 每周期 5 分钟续期额度，均为真实秒。"""
    return GuardMachine(MachineConfig(interval_sec=1200.0, window_sec=3600.0,
                                      absent_end_sec=90.0, lock_sec=300.0,
                                      cycle_cap_sec=300.0), now=0.0)


def _run(m: GuardMachine, seconds: float, present: bool = True, step: float = 1.0) -> None:
    t = m._now
    total = 0.0
    while total < seconds - 1e-9:
        dt = min(step, seconds - total)
        t += dt
        total += dt
        m.tick(t, present)


def _app(tmp_path: Path, dev_exit: bool = True) -> GuardApp:
    cfg = Config()
    cfg.dev_exit = dev_exit
    cfg = cfg.normalized()
    app = GuardApp(SimpleNamespace(after=lambda _ms, _fn: None), cfg, Store(tmp_path),
                   presence_source=object(), test_mode=True)
    app.machine = _machine()
    return app


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _quiz_records(tmp_path: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted((tmp_path / "quiz").glob("*.jsonl")):
        out.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return out


@pytest.fixture
def no_windows(monkeypatch):
    calls = {"minimize": [], "restore": [], "foreground": []}
    monkeypatch.setattr(winutil, "window_alive", lambda hwnd: True)
    monkeypatch.setattr(winutil, "minimize_window", lambda hwnd: calls["minimize"].append(int(hwnd)) or True)
    monkeypatch.setattr(winutil, "restore_window", lambda hwnd: calls["restore"].append(int(hwnd)) or True)
    monkeypatch.setattr(winutil, "force_foreground", lambda hwnd: calls["foreground"].append(int(hwnd)) or True)
    return calls


def test_study_minimizes_browser_and_blocks_for_five_minutes(tmp_path, no_windows):
    """点「我去学习」：浏览器最小化（不关）+ 300 秒内前台活跃也不计时。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    assert m.phase == Phase.INTERRUPT

    app.study_flow()

    assert no_windows["minimize"] == [555]          # 浏览器被推到后台，而不是关闭
    assert m.phase == Phase.LOCKED
    assert m.lock_left == pytest.approx(300, abs=0.5)
    assert m.session_watched == pytest.approx(1201, abs=1)   # 会话总时长保留，但不再增长

    # 锁定期内即使浏览器在前台、用户活跃，也一秒都不累计（倒计时按真实时间走）
    for t in range(1202, 1500):
        res = m.tick(float(t), True, blocked=True)
        assert res.watched_delta == 0.0
        assert m.phase == Phase.LOCKED
    assert m.session_watched == pytest.approx(1201, abs=1)

    # 299 秒后仍在锁定期；到第 300 秒自动解锁，重新从 0 计时
    res = m.tick(1501.0, True, blocked=True)
    assert "lock_end" in res.events
    assert m.phase == Phase.COUNTING
    res = m.tick(1502.0, True)
    assert res.watched_delta == pytest.approx(1.0, abs=0.2)


def test_six_minutes_is_not_reported_as_twenty(tmp_path):
    """只累计了 360 秒前台活跃时间：状态里就是 6 分钟，不打断、不虚报 20 分钟。"""
    app = _app(tmp_path)
    m = app.machine
    m.tick(0.0, True)
    _run(m, 360)

    status = app.status()["machine"]
    assert status["session_seconds"] == pytest.approx(360, abs=1)
    assert status["window_watched"] == pytest.approx(360, abs=1)
    assert status["phase"] == "counting"
    assert status["next_interrupt_in"] == pytest.approx(840, abs=2)
    assert _events(tmp_path) == []                  # 没有打断，也没有落任何打断记录


def test_renewal_logs_and_caps_at_five_minutes_per_cycle(tmp_path, no_windows):
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    app.overlay = _Overlay()
    app._overlay_kind = "lock"

    app.do_renew(5)                                  # 锁定期续满 5 分钟
    assert m.phase == Phase.EXTEND
    assert m.cycle_used == pytest.approx(300)
    renews = [e for e in _events(tmp_path) if e.get("type") == "renew"]
    assert len(renews) == 1
    assert renews[0]["minutes"] == 5
    assert renews[0]["granted_seconds"] == pytest.approx(300)
    assert renews[0]["cycle_used"] == pytest.approx(300)
    assert "at" in renews[0]
    quiz = [r for r in _quiz_records(tmp_path) if r.get("record") == "renew"]
    assert len(quiz) == 1 and quiz[0]["cycle_used_seconds"] == pytest.approx(300)

    # 5 分钟延长用完 → 再次打断；本周期额度已 0，没有第二次
    _run(m, 301)
    assert m.phase == Phase.INTERRUPT
    app.overlay = _Overlay()
    app.do_extend(5)
    assert m.phase == Phase.INTERRUPT
    assert m.cycle_used == pytest.approx(300)
    denied = [e for e in _events(tmp_path) if e.get("type") == "extend_denied"]
    assert len(denied) == 1
    assert m.state_code() == "EXHAUSTED"


def test_lock_spec_offers_only_remaining_allowance(tmp_path):
    app = _app(tmp_path)
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    m.cycle_used = 240.0                             # 本周期只剩 60 秒
    spec = app.lock_spec()
    assert spec["mode"] == "lock"
    assert spec["title"] == "现在还不能看"
    assert spec["extendOptions"] == [1]
    assert spec["remainingSeconds"] == pytest.approx(m.lock_left, abs=0.1)
    assert spec["devExit"] is True
    assert spec["state"] == "LOCK"


def test_dismiss_lock_layer_keeps_browser_locked(tmp_path, no_windows):
    """锁定期点叉：层真的关了，但浏览器继续最小化、倒计时照走（不是放行）。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    ov = _Overlay()
    app.overlay = ov
    app._overlay_kind = "lock"

    app.dismiss_overlay("x")

    assert ov.closed is True
    assert app.overlay is None
    assert m.phase == Phase.LOCKED
    assert m.lock_left > 0
    assert no_windows["minimize"] == [555, 555]
    assert any(e.get("type") == "dismiss" and e.get("mode") == "lock" for e in _events(tmp_path))


def test_dismiss_interrupt_layer_does_not_grant_access(tmp_path, no_windows):
    """打断页点叉同样不能直接放行：按“我去学习”处理（最小化 + 5 分钟锁定）。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.overlay = _Overlay()
    app._overlay_kind = "interrupt"

    app.dismiss_overlay("esc")

    assert m.phase == Phase.LOCKED
    assert no_windows["minimize"] == [555]
    assert any(e.get("type") == "dismiss" and e.get("mode") == "interrupt" for e in _events(tmp_path))
    assert any(e.get("type") == "study" for e in _events(tmp_path))


def test_dev_exit_logs_state_and_restores_browser(tmp_path, no_windows):
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    app.overlay = _Overlay()
    app._overlay_kind = "lock"
    finished: list = []
    app.finish_quit = lambda reason=None: finished.append(reason)

    app.dev_exit("button")

    from guard.cooldown import ExitReason
    assert finished == [ExitReason.DEV]
    dev = [e for e in _events(tmp_path) if e.get("type") == "dev_exit"]
    assert len(dev) == 1
    assert dev[0]["state"] == "LOCK"
    assert dev[0]["phase"] == "locked"
    assert no_windows["restore"] == [555] and no_windows["foreground"] == [555]


def test_dev_exit_switch_off_does_nothing(tmp_path, no_windows):
    app = _app(tmp_path, dev_exit=False)
    app._prev_foreground = 555
    app.machine.tick(0.0, True)
    finished: list[int] = []
    app.finish_quit = lambda reason=None: finished.append(1)

    app.dev_exit("button")

    assert finished == []
    assert no_windows["restore"] == []
    assert any(e.get("type") == "dev_exit_ignored" for e in _events(tmp_path))
    assert app.status()["config"]["dev_exit"] is False

