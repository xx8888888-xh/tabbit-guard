"""时钟跳变容错：计时只走单调时钟，墙钟跳变只记录、不改账。"""
from __future__ import annotations

import time

import pytest

from guard import clock
from guard.machine import GuardMachine, MachineConfig, Phase
from guard.store import Store


@pytest.fixture(autouse=True)
def _reset_clock_injection():
    clock.reset_injection()
    yield
    clock.reset_injection()


def test_detect_ignores_normal_drift():
    # 正常校时造成的毫秒级漂移不算跳变
    assert clock.detect_jump(1000.0, 1000.7, 10.0, 10.6) is None
    assert clock.detect_jump(1000.0, 1000.0, 10.0, 10.5) is None


def test_detect_forward_jump():
    j = clock.detect_jump(1000.0, 1000.0 + 37845.0, 10.0, 10.5)
    assert j is not None
    assert j["direction"] == "forward"
    assert abs(j["delta_seconds"] - 37844.5) < 1.0
    assert j["threshold"] == 60.0


def test_detect_backward_jump():
    j = clock.detect_jump(1000.0, 1000.0 - 37845.0, 10.0, 10.5)
    assert j is not None
    assert j["direction"] == "backward"
    assert abs(j["delta_seconds"] + 37844.5) <= 1.0


def test_injection_moves_wall_not_monotonic():
    m0, w0 = clock.mono_now(), clock.wall_now()
    clock.inject_jump(37845.0)
    m1, w1 = clock.mono_now(), clock.wall_now()
    assert abs((w1 - w0) - 37845.0) < 0.2
    assert m1 - m0 < 1.0                     # 单调时钟不受影响
    assert clock.wall_now() - time.time() > 37000


def test_machine_only_consumes_monotonic_time():
    """Machine.tick 的入参就是单调时钟，墙钟怎么跳都不会影响累计与打断。"""
    m = GuardMachine(MachineConfig(interval_sec=20.0), now=0.0)
    for i in range(1, 22):
        m.tick(float(i), True)
    assert abs(m.watched - 21.0) < 0.01
    assert m.phase == Phase.INTERRUPT
    assert m.interrupts == 1


def test_same_date_repeated_does_not_reset_stats(tmp_path, monkeypatch):
    """校时把日期跳回同一天时，当日统计继续累加，不会被清零。"""
    st = Store(tmp_path)
    monkeypatch.setenv("TABBIT_GUARD_FAKE_DATE", "2026-11-07")
    for _ in range(3):
        st.log("interrupt")
    monkeypatch.setenv("TABBIT_GUARD_FAKE_DATE", "2026-11-08")
    st.log("interrupt")
    monkeypatch.setenv("TABBIT_GUARD_FAKE_DATE", "2026-11-07")  # 时钟跳回同一天
    st.log("extend", minutes=5)
    s = st.summary("2026-11-07")
    assert s.interrupts == 3
    assert s.extends == 1 and s.extend_min == 5
    assert st.summary("2026-11-08").interrupts == 1
