"""退出原因分流、冷却截止时刻、state.json 抗覆盖。"""
from __future__ import annotations

from datetime import datetime

from guard.cooldown import (ExitReason, classify_quiz_exit, cooldown_until,
                            cooldown_view, no_auto_resurrect, quit_blob,
                            state_blob)


def ts(*args) -> float:
    return datetime(*args).timestamp()


def test_quota_and_user_cooldown_to_next_midnight_of_quit_day():
    quit_at = ts(2026, 11, 7, 23, 50, 0)          # 昨天 23:50 退出
    expect = ts(2026, 11, 8, 0, 0, 0)             # 锁到“退出那天”的次日 00:00
    assert cooldown_until(ExitReason.QUOTA, quit_at) == expect
    assert cooldown_until(ExitReason.USER, quit_at) == expect
    # 今天凌晨 01:00 打开：已经到期，不能被“今天+1”误锁到明天
    assert cooldown_view({"quit_at": expect, "quit_reason": "user_ended"},
                         ts(2026, 11, 8, 1, 0, 0))["active"] is False


def test_quota_midday_blocks_until_next_midnight():
    quit_at = ts(2026, 11, 8, 9, 0, 0)
    assert cooldown_until(ExitReason.QUOTA, quit_at) == ts(2026, 11, 9, 0, 0, 0)


def test_temporary_cooldown_is_30_minutes():
    quit_at = ts(2026, 11, 8, 9, 0, 0)
    assert cooldown_until(ExitReason.TEMP, quit_at) == quit_at + 1800
    assert cooldown_view({"quit_at": quit_at + 1800, "quit_reason": "temporary"},
                         quit_at + 1700)["active"] is True
    assert cooldown_view({"quit_at": quit_at + 1800, "quit_reason": "temporary"},
                         quit_at + 1900)["active"] is False


def test_developer_has_no_cooldown_and_never_auto_resurrects():
    quit_at = ts(2026, 11, 8, 9, 0, 0)
    assert cooldown_until(ExitReason.DEV, quit_at) == 0.0
    assert no_auto_resurrect(ExitReason.DEV) is True
    blob = quit_blob(ExitReason.DEV, quit_at)
    assert blob["quit_at"] == 0.0 and blob["no_auto_resurrect"] is True
    view = cooldown_view(blob, quit_at + 86400)     # 隔一天也不能自动复活
    assert view["active"] is False and view["needs_manual"] is True


def test_quit_blob_for_other_reasons_allows_auto():
    for reason in (ExitReason.QUOTA, ExitReason.USER, ExitReason.TEMP):
        blob = quit_blob(reason, ts(2026, 11, 8, 9, 0, 0))
        assert blob["no_auto_resurrect"] is False
        assert blob["quit_reason"] == reason.value


def test_classify_quiz_exit():
    assert classify_quiz_exit("shutdown", "NORMAL") is ExitReason.TEMP
    assert classify_quiz_exit("remote", "NORMAL") is ExitReason.TEMP
    assert classify_quiz_exit("overlay", "EXHAUSTED") is ExitReason.QUOTA
    assert classify_quiz_exit("overlay", "NORMAL") is ExitReason.USER
    assert classify_quiz_exit("", "BREAK") is ExitReason.USER


def test_state_blob_keeps_quit_fields_on_every_tick():
    """抗覆盖：下一次 tick 用同一个 blob 构造函数，退出字段仍然在（不会被抹掉）。"""
    first = state_blob(ts(2026, 11, 8, 9, 0, 0), {"phase": "counting"},
                        ts(2026, 11, 9, 0, 0, 0), "quota_exhausted", False)
    second = state_blob(ts(2026, 11, 8, 9, 0, 30), {"phase": "idle"},
                        first["quit_at"], first["quit_reason"], first["no_auto_resurrect"])
    assert second["quit_at"] == ts(2026, 11, 9, 0, 0, 0)
    assert second["quit_reason"] == "quota_exhausted"
    assert second["no_auto_resurrect"] is False
    assert second["machine"] == {"phase": "idle"}


def test_auto_start_blocked_only_for_developer():
    from guard.cooldown import auto_start_blocked
    dev = {"quit_at": 0, "quit_reason": "developer", "no_auto_resurrect": True}
    assert auto_start_blocked(dev, ts(2026, 11, 8, 9, 0, 0)) is True
    temp = {"quit_at": ts(2026, 11, 8, 9, 30, 0), "quit_reason": "temporary",
            "no_auto_resurrect": False}
    assert auto_start_blocked(temp, ts(2026, 11, 8, 9, 0, 0)) is False
    assert auto_start_blocked({}, ts(2026, 11, 8, 9, 0, 0)) is False


def test_cooldown_view_defaults_when_fields_missing():
    view = cooldown_view({}, ts(2026, 11, 8, 9, 0, 0))
    assert view["active"] is False and view["needs_manual"] is False
