"""状态机单测：滑动 60 分钟窗口 >20 分钟、5 分钟禁看、续期预算、暂停/恢复、崩溃重启、时间缩放。"""
from __future__ import annotations

import pytest

from guard.config import Config
from guard.machine import GuardMachine, MachineConfig, Phase, TickResult


def make(interval=1200.0, absent=90.0, now=0.0, window=3600.0, lock=300.0, cap=300.0):
    return GuardMachine(
        MachineConfig(interval_sec=interval, absent_end_sec=absent, window_sec=window,
                      lock_sec=lock, cycle_cap_sec=cap),
        now=now,
    )


def run_seconds(m, seconds, present=True, blocked=False, step=1.0, counting=None):
    """按固定步长推进时间，返回这一段的聚合结果。"""
    t = m._now
    agg = TickResult()
    total = 0.0
    while total < seconds - 1e-9:
        dt = min(step, seconds - total)
        t += dt
        total += dt
        res = m.tick(t, present, blocked, counting=counting)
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


def test_background_or_minimized_pauses_without_ending_session():
    """浏览器还在、只是切后台/最小化：停表但会话保留；回前台接着计时。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 10)
    assert m.session_watched == pytest.approx(10.0, abs=0.2)

    # 后台 120 秒（远大于 absent_end_sec=90）：只暂停，不结束会话、不进 AWAIT_PICK
    res = run_seconds(m, 120, counting=False)
    assert "session_end" not in res.events
    assert m.session_active is True
    assert m.phase == Phase.ABSENT
    assert m.session_watched == pytest.approx(10.0, abs=0.2)

    # 回到前台：同一个会话继续累计
    res = run_seconds(m, 5, counting=True)
    assert "session_resume" in res.events
    assert m.phase == Phase.COUNTING
    assert m.session_watched == pytest.approx(15.0, abs=0.3)


def test_remaining_watch_sec_survives_background_pause():
    """暂停/最小化只停表，剩余可看额度保持不动，状态窗才有正确的“还能看”。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 600)
    assert m.remaining_watch_sec() == pytest.approx(600.0, abs=1.0)
    run_seconds(m, 30, counting=False)
    assert m.remaining_watch_sec() == pytest.approx(600.0, abs=1.0)
    assert m.phase == Phase.ABSENT


def test_countdown_decreases_every_watched_second():
    """倒计时必须看 1 秒减 1 秒，哪怕窗口里还压着更早的观看记录。"""
    m = make(interval=1200.0, window=3600.0)
    m.watch_log = [(0.0, 1500.0)]   # 更早的历史观看记录（修复前会被当成“已用额度”）
    m._now = 1500.0
    m.begin_watch()
    last = m.remaining_watch_sec()
    assert last == pytest.approx(1200.0, abs=0.1)
    t = 1500.0
    for _ in range(600):
        t += 1.0
        m.tick(t, True)
        cur = m.remaining_watch_sec()
        assert cur == pytest.approx(last - 1.0, abs=0.2)   # 只减不增
        last = cur
    assert m.remaining_watch_sec() == pytest.approx(600.0, abs=1.0)


def test_remaining_does_not_grow_when_old_watch_time_ages_out():
    """后台停留很久让旧记录滑出窗口：剩余额度也不能被“回填”得更多。"""
    m = make(interval=1200.0, window=3600.0)
    m.tick(0.0, True)
    run_seconds(m, 600)
    assert m.remaining_watch_sec() == pytest.approx(600.0, abs=1.0)
    run_seconds(m, 3100, counting=False)    # 旧记录开始滑出窗口
    assert m.remaining_watch_sec() == pytest.approx(600.0, abs=1.0)   # 不能变多
    run_seconds(m, 10, counting=True)
    assert m.remaining_watch_sec() == pytest.approx(590.0, abs=1.0)


def test_interrupt_only_after_window_sum_exceeds_20_minutes():
    """严格大于 1200 秒：整 1200 秒不打断，1201 秒才打断。"""
    m = make()
    m.tick(0.0, True)
    res = run_seconds(m, 1200, step=2.0)
    assert "interrupt" not in res.events
    assert m.phase == Phase.COUNTING
    res = run_seconds(m, 2, step=2.0)
    assert "interrupt" in res.events
    assert m.phase == Phase.INTERRUPT
    assert m.interrupts == 1


def test_six_minutes_never_reported_as_twenty():
    """只真的看了 6 分钟：窗口账本 6 分钟，不打断、不记账成 20 分钟。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 360)
    assert m.session_watched == pytest.approx(360, abs=1)
    assert m.window_watched() == pytest.approx(360, abs=1)
    assert m.interrupts == 0 and m.phase == Phase.COUNTING
    # 走开 20 分钟（浏览器不在前台，不计时）：会话结束 → 等用户重新选时长，不偷偷累计
    run_seconds(m, 1200, present=False)
    assert m.session_active is False
    assert m.phase == Phase.AWAIT_PICK
    m.tick(m._now + 1, True)
    assert m.session_watched == 0
    assert m.next_interrupt_in() is None
    # 用户确认 20 分钟 → 从 0 起算
    m.set_watch_limit(1200)
    assert m.next_interrupt_in() == pytest.approx(1200, abs=2)


def test_two_hours_with_only_twenty_minutes_watching_does_not_interrupt():
    """两小时里累计看了 20 分钟，但中途休息过一次：每轮按用户确认的预算单独算。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 600)
    run_seconds(m, 3000, present=False)   # 会话结束
    assert m.phase == Phase.AWAIT_PICK
    m.tick(m._now + 1, True)
    m.set_watch_limit(1200)               # 重新确认 20 分钟
    run_seconds(m, 600)
    assert m.interrupts == 0
    assert m.phase == Phase.COUNTING


def test_short_absence_keeps_accumulating_in_same_window():
    """切走 60 秒（会话未结束）：两段合成 60 分钟窗口内的累计。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 700)
    run_seconds(m, 60, present=False)
    m.tick(m._now + 1, True)
    res = run_seconds(m, 501)
    assert "interrupt" in res.events
    assert m.interrupts == 1
    assert m.phase == Phase.INTERRUPT
    # 自然打断清空账本：下一个 20 分钟从 0 起算
    assert m.window_watched() == pytest.approx(0, abs=1)


def test_window_entries_age_out_after_sixty_minutes():
    """滑出 60 分钟窗口的旧账不再参与判定。"""
    m = make()
    m.tick(0.0, True)
    run_seconds(m, 1000)
    run_seconds(m, 3700, present=False)  # 旧账被窗口剔除（会话结束后账本仍保留）
    m.tick(m._now + 1, True)
    assert m.window_watched() == pytest.approx(0, abs=1)
    run_seconds(m, 1100)
    assert m.interrupts == 0


def test_no_accumulation_while_interrupted():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    before = m.session_watched
    res = run_seconds(m, 600, blocked=True)
    assert res.watched_delta == 0
    assert m.session_watched == before
    assert m.interrupts == 1


def test_extend_requires_interrupt_state():
    m = make()
    m.tick(0, True)
    with pytest.raises(ValueError):
        m.resolve_extend(3)


@pytest.mark.parametrize("minutes", [1, 2, 3, 4, 5])
def test_extend_one_to_five_minutes(minutes):
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    sec = m.resolve_extend(minutes)
    assert sec == minutes * 60
    assert m.phase == Phase.EXTEND
    assert m.watched == 0.0
    assert m.extends == 1
    res = run_seconds(m, sec + 1)
    assert "lock_begin" in res.events        # 看满 5 分钟 → 直接 10 分钟强制休息
    assert m.phase == Phase.LOCKED and m.lock_kind == "full"
    assert m.lock_left == pytest.approx(m.cfg.lock_sec, abs=2)
    assert m.interrupts == 1                 # 不再进“打断页”
    res2 = run_seconds(m, m.cfg.lock_sec + 2)
    assert "lock_end" in res2.events
    assert m.phase == Phase.AWAIT_PICK       # 休息结束仍压着，等用户重新选时长


def test_extend_caps_at_five_minutes():
    """单次“继续看”最多 5 分钟：用完直接进强制休息，没有第二次延长机会。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    assert m.resolve_extend(20) == pytest.approx(300)
    assert m.remaining_cycle_allowance() == pytest.approx(0)
    res = run_seconds(m, 301)
    assert "lock_begin" in res.events
    assert m.phase == Phase.LOCKED


def test_extend_clock_only_runs_while_watching():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    m.resolve_extend(3)
    run_seconds(m, 60, present=False)
    assert m.extra_left == pytest.approx(180, abs=0.5)


def test_skip_until_does_not_charge_the_stall_before_extend():
    """关界面卡了 2 秒：这 2 秒不该从刚授予的 5 分钟里扣掉。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    assert m.phase == Phase.INTERRUPT
    m.skip_until(m._now + 2)
    m.resolve_extend(5)
    m.tick(m._now, True)
    assert m.extra_left == pytest.approx(300, abs=0.5)
    run_seconds(m, 60)
    assert m.extra_left == pytest.approx(240, abs=0.6)


def test_study_locks_browser_for_five_minutes():
    """「我去学习」→ 5 分钟禁看：这段时间前台/活跃也不计时，倒计时走真实时间。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    m.resolve_study()
    assert m.phase == Phase.LOCKED
    assert m.lock_left == pytest.approx(300, abs=0.5)
    assert m.window_watched() == 0  # 真休息一次，账本与续期预算一起归零
    assert m.cycle_used == 0
    res = run_seconds(m, 299)
    assert res.watched_delta == 0
    assert m.lock_left == pytest.approx(1, abs=1)
    assert m.phase == Phase.LOCKED
    res = run_seconds(m, 2)
    assert "lock_end" in res.events
    assert m.phase == Phase.AWAIT_PICK       # 休息结束：浏览器保持最小化，等重新选时长
    assert m.watched == 0.0
    assert m.interrupts == 1
    # 用户重新确认时长后才继续计时
    m.set_watch_limit(1200)
    res = run_seconds(m, 10)
    assert res.watched_delta == pytest.approx(10, abs=1)


def test_lock_survives_browser_shutdown_and_reopen():
    """锁定期内浏览器被关掉再打开，不能因此跳过剩余禁看时间。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    m.resolve_study()
    run_seconds(m, 100, present=False)   # 会话结束，但锁定期不提前结束
    assert m.phase == Phase.LOCKED
    assert m.session_active is False
    m.tick(m._now + 1, True)             # 重新打开
    assert m.phase == Phase.LOCKED and m.session_active is True
    res = run_seconds(m, 5)
    assert res.watched_delta == 0
    res = run_seconds(m, 200)
    assert "lock_end" in res.events


def test_renew_from_lock_respects_budget_and_counts():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    m.resolve_study()
    assert m.renew_from_lock(2) == pytest.approx(120)
    assert m.phase == Phase.EXTEND
    assert m.cycle_used == pytest.approx(120)
    assert m.renewals == 1
    # 续的 2 分钟用完 → 直接进强制休息（不再有第二轮“继续看”）
    res = run_seconds(m, 121)
    assert "lock_begin" in res.events
    assert m.phase == Phase.LOCKED
    run_seconds(m, m.cfg.lock_sec + 2)
    assert m.phase == Phase.AWAIT_PICK
    m.set_watch_limit(1200)                  # 新一轮额度重置
    assert m.remaining_cycle_allowance() == pytest.approx(300)


def test_renew_rejected_when_not_locked():
    m = make()
    m.tick(0, True)
    run_seconds(m, 100)
    with pytest.raises(ValueError):
        m.renew_from_lock(5)
    assert m.renewals == 0


def test_short_absence_pauses_but_keeps_session():
    m = make()
    m.tick(0, True)
    run_seconds(m, 600)
    run_seconds(m, 30, present=False)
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
    assert m.phase == Phase.AWAIT_PICK        # 下次打开浏览器要先选时长


def test_crash_restart_within_grace_is_same_session():
    m = make(absent=90)
    m.tick(0, True)
    run_seconds(m, 659)
    run_seconds(m, 80, present=False)
    before = m.session_watched
    m.tick(m._now + 1, True)
    assert m.session_active is True
    assert m.session_watched == pytest.approx(before, abs=1)
    assert m.interrupts == 0
    run_seconds(m, 545)
    assert m.interrupts == 1


def test_guard_started_after_browser_already_running():
    m = make()
    res = m.tick(0.0, True)
    assert "session_start" in res.events
    assert m.phase == Phase.COUNTING
    assert m.session_watched == 0.0


def test_window_closed_stops_counting_immediately():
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
    run_seconds(m, cfg.interval_sec + 1)
    sec = m.resolve_extend(cfg.grace_min, scale=cfg.time_scale)
    assert sec == pytest.approx(5 * 60 * 0.02)
    res = run_seconds(m, sec)
    assert "lock_begin" in res.events        # 延长用完 → 直接强制休息
    assert m.phase == Phase.LOCKED


def test_config_window_and_lock_come_from_settings():
    cfg = Config(interval_min=20, window_min=60, lock_min=5, cycle_extend_min=5, time_scale=0.01)
    mc = MachineConfig.from_config(cfg)
    assert mc.window_sec == pytest.approx(3600 * 0.01)
    assert mc.lock_sec == pytest.approx(300 * 0.01)
    assert mc.cycle_cap_sec == pytest.approx(300 * 0.01)


def test_multiple_windows_do_not_double_count():
    m = make()
    for i in range(1202):
        m.tick(float(i + 1), True)
    assert m.session_watched == pytest.approx(1202, abs=1)
    assert m.interrupts == 1


def test_clock_jump_is_capped():
    m = make()
    m.tick(0, True)
    m.tick(1000, True)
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
    assert m2.window_watched() == pytest.approx(300, abs=2)


def test_restore_keeps_lock_left():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    m.resolve_study()
    run_seconds(m, 100)
    m2 = make()
    m2.restore(m.snapshot())
    assert m2.phase == Phase.LOCKED
    assert m2.lock_left == pytest.approx(200, abs=2)


def test_restore_interrupt_returns_to_counting():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    m2 = make()
    m2.restore(m.snapshot())
    assert m2.phase == Phase.COUNTING


def test_restore_tolerates_corrupt_fields():
    """state.json 被改坏（null/字符串/坏数组）时只能回落默认值，不能让守门员起不来。"""
    m = make()
    m.restore({
        "phase": "locked", "session_active": "yes", "watched": "oops",
        "watch_log": [["x"], (1, 2, 3), (0, 5)], "lock_left": None,
        "extra_left": float("nan"), "interrupts": ["x"], "watch_limit_sec": "bad",
    })
    assert m.phase == Phase.LOCKED
    assert m.watched == 0.0 and m.extra_left == 0.0 and m.lock_left == 0.0
    assert m.watch_log == [(0.0, 5.0)]
    assert m.interrupts == 0


def test_set_watch_limit_cannot_bypass_lock_interrupt_or_extend():
    """入口重新选时长不能把强制休息/打断页/延长清零（否则重开浏览器即可绕过）。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    assert m.phase == Phase.INTERRUPT
    with pytest.raises(ValueError):
        m.set_watch_limit(1800)

    m.resolve_extend(5)
    assert m.phase == Phase.EXTEND
    with pytest.raises(ValueError):
        m.set_watch_limit(1800)

    locked = make()
    locked.tick(0, True)
    run_seconds(locked, 1202)
    locked.resolve_study()
    with pytest.raises(ValueError):
        locked.set_watch_limit(1800)
    assert locked.phase == Phase.LOCKED and locked.lock_left > 0


def test_study_still_locks_when_browser_session_already_ended():
    """浏览器在打断期间关掉（session_active=False）：点“去学习”仍必须进入真实倒数的锁定。"""
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    run_seconds(m, 120, present=False)        # 超过 absent_end：会话结束，但打断阶段保留
    assert m.session_active is False and m.phase == Phase.INTERRUPT

    m.resolve_study()
    assert m.phase == Phase.LOCKED
    before = m.lock_left
    run_seconds(m, 10, present=False)
    assert m.lock_left == pytest.approx(before - 10, abs=1)   # 没有浏览器也要倒数


def test_extend_enters_extend_even_without_session():
    m = make()
    m.tick(0, True)
    run_seconds(m, 1202)
    run_seconds(m, 120, present=False)
    assert m.session_active is False
    assert m.resolve_extend(5) > 0
    assert m.phase == Phase.EXTEND


def test_time_scale_from_config():
    cfg = Config(interval_min=20, grace_min=5, time_scale=0.01)
    mc = MachineConfig.from_config(cfg)
    assert mc.interval_sec == pytest.approx(12.0)
    assert cfg.extension_sec(3) == pytest.approx(1.8)


def test_mini_rest_blocks_extend_then_allows_after_30s():
    """看完先强制休息 30 秒（期间不能续期），结束后才允许“继续看 5 分钟”。"""
    m = GuardMachine(
        MachineConfig(interval_sec=60.0, absent_end_sec=90.0, window_sec=3600.0,
                      lock_sec=300.0, mini_lock_sec=10.0, cycle_cap_sec=300.0))
    t = 0.0
    m.tick(t, True)
    while m.phase != Phase.INTERRUPT and t < 120.0:
        t += 1.0
        m.tick(t, True)
    assert m.phase == Phase.INTERRUPT
    assert m.start_mini_lock() == pytest.approx(10.0)
    assert m.phase == Phase.LOCKED and m.lock_kind == "mini"
    with pytest.raises(ValueError):
        m.resolve_extend(5)
    t += 4.0
    assert m.tick(t, True).events == []          # 4 秒后还在强制休息
    assert m.phase == Phase.LOCKED
    res = TickResult()
    for _ in range(8):                           # 逐秒推进：单次 tick 最多计 5 秒
        t += 1.0
        got = m.tick(t, True)
        if "mini_rest_end" in got.events:
            res = got
            break
    assert "mini_rest_end" in res.events
    assert m.phase == Phase.INTERRUPT and m.lock_kind == ""
    grant = m.resolve_extend(5)
    assert grant == pytest.approx(300.0)         # 这时才允许继续看 5 分钟
    assert m.phase == Phase.EXTEND and m.extra_left == pytest.approx(300.0)


def test_continue_after_mini_rest_leads_to_full_lock():
    """半分钟休息 → 继续看 5 分钟 → 直接 10 分钟强制休息（不给第二次继续看）。"""
    m = GuardMachine(
        MachineConfig(interval_sec=60.0, absent_end_sec=90.0, window_sec=3600.0,
                      lock_sec=300.0, mini_lock_sec=1.0, cycle_cap_sec=300.0))
    t = 0.0
    m.tick(t, True)
    while m.phase != Phase.INTERRUPT and t < 120.0:
        t += 1.0
        m.tick(t, True)
    m.start_mini_lock()
    t += 2.0
    assert "mini_rest_end" in m.tick(t, True).events
    assert m.resolve_extend(5) == pytest.approx(300.0)
    for _ in range(320):                        # 5 分钟延长逐秒走完
        t += 1.0
        m.tick(t, True)
        if m.phase == Phase.LOCKED:
            break
    assert m.phase == Phase.LOCKED and m.lock_kind == "full"
    assert m.lock_left > 0
    for _ in range(310):                        # 强制休息逐秒走完
        t += 1.0
        m.tick(t, True)
        if m.phase == Phase.AWAIT_PICK:
            break
    assert m.phase == Phase.AWAIT_PICK          # 结束也不放行，等用户重新选时长
    m.set_watch_limit(600.0)                    # 用户确认 10 分钟 → 才开始下一轮
    assert m.phase == Phase.COUNTING
