"""状态机单测：20 分钟、5 分钟应急、延长 1-5 分钟、暂停/恢复、崩溃重启、时间缩放。"""
from __future__ import annotations

import pytest

from guard.config import Config
from guard.machine import GuardMachine, MachineConfig, Phase, TickResult


def make(interval=1200.0, absent=90.0, now=0.0):
    return GuardMachine(MachineConfig(interval_sec=interval, absent_end_sec=absent), now=now)


def run_seconds(m, seconds, present=True, blocked=False, step=1.0):
    """按固定步长推进时间，返回这一段的聚合结果。"""
    t = m._now
    agg = TickResult()
    total = 0.0
    while total < seconds - 1e-9:
        dt = min(step, seconds - total)
        t += dt
        total += dt
        res = m.tick(t, present, blocked)
        agg.watched_delta += res.watched_delta
        agg.events.extend(res.events)
    return agg


def test_initially_idle():
    m = make()
    assert m.phase == Phase.IDLE and not m.session_active


def test_session_starts_when_browser_present():
    m = make()
    res = m.tick(1.0, True)
    assert "session_start" in res.events
    assert m.phase == Phase.COUNTING and m.session_active


def test_interrupt_at_20_minutes():
    m = make()
    m.tick(0.0, True)
    res = run_seconds(m, 1200, step=2.0)
    assert "interrupt" in res.events
    assert m.phase == Phase.INTERRUPT
    assert m.interrupts == 1
    assert 1199 <= m.session_watched <= 1201


def test_no_accumulation_while_interrupted():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1200)
    before = m.session_watched
    res = run_seconds(m, 600, blocked=True)
    assert res.watched_delta == 0
    assert m.session_watched == before
    assert m.interrupts == 1  # 不会重复打断


def test_extend_requires_interrupt_state():
    m = make()
    m.tick(0, True)
    with pytest.raises(ValueError):
        m.resolve_extend(3)


@pytest.mark.parametrize("minutes", [1, 2, 3, 4, 5])
def test_extend_one_to_five_minutes(minutes):
    m = make()
    m.tick(0, True)
    run_seconds(m, 1200)
    sec = m.resolve_extend(minutes)
    assert sec == minutes * 60
    assert m.phase == Phase.EXTEND
    assert m.watched == 0.0
    assert m.extends == 1
    # 延长到期 -> 再次打断
    res = run_seconds(m, sec + 1)
    assert "interrupt" in res.events
    assert m.interrupts == 2
    assert m.phase == Phase.INTERRUPT


def test_extend_clock_only_runs_while_watching():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1200)
    m.resolve_extend(3)
    run_seconds(m, 60, present=False)  # 浏览器不在时不倒计时
    assert m.extra_left == pytest.approx(180, abs=0.5)


def test_skip_until_does_not_charge_the_stall_before_extend():
    """关界面卡了 2 秒：这 2 秒不该从刚授予的 5 分钟里扣掉。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1200)
    assert m.phase == Phase.INTERRUPT
    # 界面挡着，主线程卡了 2 秒后才把点击送达并关掉界面
    m.skip_until(1202.0)
    m.resolve_extend(5)
    m.tick(1202.0, True)
    assert m.extra_left == pytest.approx(300, abs=0.5)
    run_seconds(m, 60)
    assert m.extra_left == pytest.approx(240, abs=0.6)


def test_study_resets_cycle():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1200)
    m.resolve_study()
    assert m.phase == Phase.COUNTING
    assert m.watched == 0.0
    # 再从 0 起算 20 分钟
    run_seconds(m, 1199)
    assert m.interrupts == 1
    res = run_seconds(m, 2)
    assert "interrupt" in res.events and m.interrupts == 2


def test_short_absence_pauses_but_keeps_session():
    m = make()
    m.tick(0, True)
    run_seconds(m, 600)
    run_seconds(m, 30, present=False)  # 短暂切走
    assert m.phase == Phase.ABSENT
    assert m.session_active is True
    assert m.watched == pytest.approx(600, abs=1)
    res = m.tick(m._now + 1, True)
    assert "session_resume" in res.events


def test_long_absence_ends_session():
    m = make()
    m.tick(0, True)
    run_seconds(m, 600)
    res = run_seconds(m, 95, present=False)
    assert "session_end" in res.events
    assert m.session_active is False
    assert m.watched == 0.0
    assert m.phase == Phase.IDLE


def test_crash_restart_within_grace_is_same_session():
    m = make(absent=90)
    m.tick(0, True)
    run_seconds(m, 659)
    run_seconds(m, 80, present=False)  # 崩溃 -> 80 秒后重启
    before = m.session_watched
    m.tick(m._now + 1, True)  # 回来了
    assert m.session_active is True
    assert m.session_watched == pytest.approx(before, abs=1)
    assert m.interrupts == 0
    # 距 20 分钟只差约 541 秒，不应重新起算
    run_seconds(m, 545)
    assert m.interrupts == 1


def test_guard_started_after_browser_already_running():
    """开机时浏览器已在跑：守门员首轮 tick 就能抓到，并从 0 起算。"""
    m = make()
    res = m.tick(0.0, True)
    assert "session_start" in res.events
    assert m.phase == Phase.COUNTING
    assert m.session_watched == 0.0


def test_window_closed_stops_counting_immediately():
    """窗口消失（进程常驻）→ presence.counts=False → 立刻停止累计。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 120)
    before = m.session_watched
    run_seconds(m, 10, present=False)
    assert m.session_watched == pytest.approx(before, abs=0.01)
    assert m.phase == Phase.ABSENT


def test_grace_comes_from_config():
    cfg = Config(interval_min=20, grace_min=5, time_scale=0.02)
    m = GuardMachine(MachineConfig.from_config(cfg), now=0.0)
    m.tick(0.0, True)
    run_seconds(m, cfg.interval_sec)
    sec = m.resolve_extend(cfg.grace_min, scale=cfg.time_scale)
    assert sec == pytest.approx(5 * 60 * 0.02)
    res = run_seconds(m, sec)
    assert "interrupt" in res.events


def test_multiple_windows_do_not_double_count():
    m = make()
    for i in range(1200):
        m.tick(float(i + 1), True)  # presence 是布尔量，多窗口不会叠加
    assert m.session_watched == pytest.approx(1200, abs=1)
    assert m.interrupts == 1


def test_clock_jump_is_capped():
    m = make()
    m.tick(0, True)
    m.tick(1000, True)  # 休眠 1000 秒
    assert m.session_watched <= 5.0


def test_state_roundtrip():
    m = make()
    m.tick(0, True)
    run_seconds(m, 300)
    snap = m.snapshot()
    m2 = make()
    m2.restore(snap)
    assert m2.session_active and m2.watched == pytest.approx(300, abs=1)
    assert m2.phase == Phase.COUNTING


def test_restore_interrupt_returns_to_counting():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1200)
    m2 = make()
    m2.restore(m.snapshot())
    assert m2.phase == Phase.COUNTING  # 打断界面不可能跨进程存活


def test_time_scale_from_config():
    cfg = Config(interval_min=20, grace_min=5, time_scale=0.01)
    mc = MachineConfig.from_config(cfg)
    assert mc.interval_sec == pytest.approx(12.0)
    assert cfg.extension_sec(3) == pytest.approx(1.8)
