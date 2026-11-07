"""时钟入口：计时一律单调时钟，墙钟只用于显示/落盘时间戳。

系统校时（w32time）可能让墙钟一次跳几百秒甚至几小时。计时（20 分钟、5 分钟应急、
延长 1~5 分钟、冷却）必须用 `mono_now()`，不能被墙钟跳变影响；`detect_jump()` 只负责
把跳变记录下来（供诊断排查），绝不据此触发打断或清零累计时长。
"""
from __future__ import annotations

import time

JUMP_THRESHOLD_SEC = 60.0

_offset = 0.0  # 仅验收注入用；生产恒为 0


def mono_now() -> float:
    """单调时钟（Windows 下等价于 GetTickCount64/QPC），不受校时影响。"""
    return time.monotonic()


def wall_now() -> float:
    """墙钟（可被验收注入跳变）。只用于日期/时间戳，不参与计时。"""
    return time.time() + _offset


def inject_jump(seconds: float) -> float:
    """验收用：模拟一次系统校时跳变（可正可负），单调时钟不受影响。"""
    global _offset
    _offset += float(seconds)
    return _offset


def reset_injection() -> None:
    global _offset
    _offset = 0.0


def detect_jump(prev_wall: float, now_wall: float, prev_mono: float, now_mono: float,
                threshold: float = JUMP_THRESHOLD_SEC) -> dict | None:
    """比较墙钟增量与单调增量；差得超过阈值就判定为一次时钟跳变。

    返回 {delta_seconds, direction, wall_seconds, mono_seconds, threshold}，没有跳变返回 None。
    """
    wall_delta = float(now_wall) - float(prev_wall)
    mono_delta = float(now_mono) - float(prev_mono)
    jump = wall_delta - mono_delta
    if abs(jump) <= threshold:
        return None
    return {
        "delta_seconds": round(jump, 1),
        "direction": "forward" if jump > 0 else "backward",
        "wall_seconds": round(wall_delta, 1),
        "mono_seconds": round(mono_delta, 3),
        "threshold": threshold,
    }
