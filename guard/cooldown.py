"""退出原因与冷却期：决定守门员退出后什么时候、能不能被自动拉回来。

分流（按已批方案）：
- `quota_exhausted` / `user_ended` → 锁到**退出那天**的次日 00:00；
- `temporary` → 冷却 30 分钟；
- `developer` → **无冷却**，且 `no_auto_resurrect=true`：入口/后台/定时器一律不得拉起。

关键：次日 00:00 用**退出时间所在日期**推导（`next_midnight(quit_at)`），
不能用“检查时今天+1”，否则昨天退的、今天凌晨打开会被误锁到明天。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum

TEMP_COOLDOWN_SEC = 1800.0
_TEMP_SOURCES = {"shutdown", "remote"}


class ExitReason(str, Enum):
    QUOTA = "quota_exhausted"     # 今日额度用完（本周期续时额度耗尽）
    USER = "user_ended"           # 用户主动结束（答完三问）
    TEMP = "temporary"            # 临时退出（关机/远程结束等）
    DEV = "developer"             # 开发者退出


def next_midnight(epoch: float) -> float:
    """退出时间所在日期对应的次日 00:00（本地时区）。"""
    dt = datetime.fromtimestamp(float(epoch))
    nxt = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def cooldown_until(reason: ExitReason, quit_at: float) -> float:
    """按退出原因算出冷却截止时刻；开发者退出没有冷却。"""
    if reason in (ExitReason.QUOTA, ExitReason.USER):
        return next_midnight(quit_at)
    if reason == ExitReason.DEV:
        return 0.0
    return float(quit_at) + TEMP_COOLDOWN_SEC


def no_auto_resurrect(reason: ExitReason) -> bool:
    return reason == ExitReason.DEV


def classify_quiz_exit(source: str, state_code: str) -> ExitReason:
    """三问退出时归类：临时来源优先；打断额度耗尽算“今日额度用完”。"""
    if (source or "") in _TEMP_SOURCES:
        return ExitReason.TEMP
    if (state_code or "") == "EXHAUSTED":
        return ExitReason.QUOTA
    return ExitReason.USER


def state_blob(saved_epoch: float, machine: dict, quit_at: float,
               quit_reason: str, no_auto_resurrect_flag: bool) -> dict:
    """`_save_state()` 的整体 blob：退出字段必须每次一起写，否则下一次 tick 会抹掉。"""
    return {
        "saved_epoch": float(saved_epoch),
        "machine": machine,
        "quit_at": float(quit_at or 0.0),
        "quit_reason": str(quit_reason or ""),
        "no_auto_resurrect": bool(no_auto_resurrect_flag),
    }


def quit_blob(reason: ExitReason, quit_at: float) -> dict:
    """并入 `_save_state()` 的退出字段：为什么退、冷却到什么时候、是否禁止自动复活。"""
    return {
        "quit_at": cooldown_until(reason, quit_at),
        "quit_reason": reason.value,
        "no_auto_resurrect": no_auto_resurrect(reason),
    }


def cooldown_view(snap: dict, now_epoch: float) -> dict:
    """读 state.json 得到的冷却视图；字段缺失时按“没有冷却、允许自动”处理。"""
    try:
        until = float(snap.get("quit_at") or 0.0)
    except (TypeError, ValueError):
        until = 0.0
    reason = str(snap.get("quit_reason") or "")
    blocked = bool(snap.get("no_auto_resurrect", False))
    return {
        "active": until > float(now_epoch),
        "until": until,
        "reason": reason,
        "no_auto_resurrect": blocked,
        "needs_manual": blocked,
    }


def auto_start_blocked(snap: dict, now_epoch: float) -> bool:
    """开机自启/后台拉起前问一句：开发者退出后永远不许自动复活。"""
    return bool(cooldown_view(snap, now_epoch)["no_auto_resurrect"])


def resume_text(until_epoch: float) -> str:
    return datetime.fromtimestamp(float(until_epoch)).strftime("%H:%M")
