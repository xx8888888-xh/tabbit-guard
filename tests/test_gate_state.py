"""密码窗状态机：连错 5 次 30 秒冷却（单调时钟）、取消/空闲、Shift 降级开关。"""
from __future__ import annotations

from guard.auth_state import AuthGate, idle_timed_out, shift_held


def _gate(ok_value="right"):
    return AuthGate(lambda text: text == ok_value, max_fails=5, cooldown_sec=30.0)


def test_wrong_then_right():
    g = _gate()
    assert g.submit("wrong", 100.0) == "wrong"
    assert g.submit("", 101.0) == "empty"
    assert g.state.fails == 1
    assert g.submit("right", 102.0) == "ok"
    assert g.state.fails == 0


def test_five_wrongs_trigger_30s_cooldown():
    g = _gate()
    for i in range(4):
        assert g.submit(f"bad{i}", 100.0 + i) == "wrong"
    assert g.submit("bad4", 104.0) == "cooldown"
    assert g.cooling(104.0) and g.cooling(133.9)
    assert abs(g.remaining(104.0) - 30.0) < 1e-6
    # 冷却期间即使密码正确也不放行
    assert g.submit("right", 110.0) == "cooldown"
    # 冷却结束：计数归零，可以重新尝试
    assert not g.cooling(134.0)
    assert g.state.fails == 0
    assert g.submit("right", 134.1) == "ok"


def test_cooldown_uses_monotonic_values_only():
    g = _gate()
    for i in range(5):
        g.submit("bad", 1000.0)
    # 只有传入的单调时间能推进冷却；与任何墙钟日期无关
    assert g.cooling(1000.0)
    g.state.cooldown_until = 1010.0
    assert g.cooling(1009.0)
    assert not g.cooling(1010.0)


def test_idle_timeout():
    assert not idle_timed_out(100.0, 159.0, 60.0)
    assert idle_timed_out(100.0, 160.0, 60.0)


def test_shift_degrade_switch(monkeypatch):
    monkeypatch.delenv("TABBIT_GUARD_FORCE_DEGRADE", raising=False)
    assert isinstance(shift_held(), bool)
    monkeypatch.setenv("TABBIT_GUARD_FORCE_DEGRADE", "1")
    assert shift_held() is True
