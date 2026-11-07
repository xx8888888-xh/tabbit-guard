"""syspower 单测：消息映射 + 监听线程冒烟（不触发真实锁屏/休眠）。"""
from __future__ import annotations

import ctypes
import threading
import time

import pytest

from guard.syspower import (
    PBT_APMRESUMEAUTOMATIC,
    PBT_APMRESUMESUSPEND,
    PBT_APMSUSPEND,
    WM_POWERBROADCAST,
    WM_WTSSESSION_CHANGE,
    WTS_SESSION_LOCK,
    WTS_SESSION_UNLOCK,
    PowerListener,
    classify_power_message,
)


@pytest.mark.parametrize(
    ("msg", "wparam", "expected"),
    [
        (WM_POWERBROADCAST, PBT_APMSUSPEND, ["suspend"]),
        (WM_POWERBROADCAST, PBT_APMRESUMESUSPEND, ["resume"]),
        (WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC, ["resume"]),
        (WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK, ["lock"]),
        (WM_WTSSESSION_CHANGE, WTS_SESSION_UNLOCK, ["unlock"]),
    ],
)
def test_classify_mapping(msg, wparam, expected):
    assert classify_power_message(msg, wparam) == expected


@pytest.mark.parametrize(
    ("msg", "wparam"),
    [
        (WM_POWERBROADCAST, 0x0000),           # 其它电源广播（如查询挂起）
        (WM_POWERBROADCAST, 0x0011),           # PBT_APMRESUMECRITICAL，不算 resume
        (WM_WTSSESSION_CHANGE, 0x0001),        # WTS_SESSION_LOGON
        (WM_WTSSESSION_CHANGE, 0x0005),        # WTS_SESSION_LOGOFF
        (0x0100, 0),                           # WM_KEYDOWN
        (PBT_APMSUSPEND, WM_POWERBROADCAST),   # 消息与 wparam 交叉错配
        (WM_WTSSESSION_CHANGE, PBT_APMSUSPEND),
        (WM_POWERBROADCAST, WTS_SESSION_UNLOCK),  # 8 不是任何电源事件码
    ],
)
def test_unknown_combinations(msg, wparam):
    assert classify_power_message(msg, wparam) == []


def test_start_alive_stop_smoke():
    """真实 start→alive→stop；stop 必须在 2 秒内返回。"""
    events: list[tuple[str, str]] = []
    listener = PowerListener(lambda kind, source: events.append((kind, source)))
    assert listener.start() is True
    assert listener.alive() is True

    t0 = time.monotonic()
    listener.stop()
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert listener.alive() is False


def test_start_and_stop_are_idempotent():
    listener = PowerListener(lambda kind, source: None)
    try:
        assert listener.start() is True
        assert listener.start() is True  # 重复 start 不崩、仍算成功
        assert listener.alive() is True
    finally:
        listener.stop()
        listener.stop()  # 重复 stop 不崩
    assert listener.alive() is False


def test_posted_power_message_reaches_callback():
    """往自己的隐藏窗口投递电源消息，验证消息循环 → 分类 → 回调这条链路。"""
    got: list[tuple[str, str]] = []
    done = threading.Event()

    def on_event(kind: str, source: str) -> None:
        got.append((kind, source))
        done.set()

    listener = PowerListener(on_event)
    assert listener.start() is True
    try:
        hwnd = listener._hwnd
        assert hwnd
        ctypes.WinDLL("user32", use_last_error=True).PostMessageW(
            hwnd, WM_POWERBROADCAST, PBT_APMSUSPEND, 0,
        )
        assert done.wait(2.0)
        assert got == [("suspend", "win32")]
    finally:
        listener.stop()


def test_callback_exception_does_not_break_wndproc():
    """回调抛异常必须被吞掉，窗口过程仍正常返回。"""
    def boom(kind: str, source: str) -> None:
        raise RuntimeError("boom")

    listener = PowerListener(boom)
    wndproc = listener._wndproc
    if wndproc is None:  # pragma: no cover - 非 Windows 平台
        pytest.skip("当前平台没有 Win32 窗口过程")
    assert wndproc(0, WM_POWERBROADCAST, PBT_APMSUSPEND, 0) == 0
    assert wndproc(0, WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK, 0) == 0
