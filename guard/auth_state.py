"""密码窗的纯逻辑状态机（可注入时钟，单测不真等 30 秒）。

- 输错只回「再试一次」，不暴露剩余次数
- 连错 5 次 → 冷却 30 秒；冷却用单调时钟（墙钟在这台机器上会慢十小时，绝不参与）
- 冷却结束后失败计数归零；取消/关闭/空闲超时都直接放弃，不进浏览器
"""
from __future__ import annotations

from dataclasses import dataclass, field

MAX_FAILS = 5
COOLDOWN_SEC = 30.0
IDLE_SEC = 60.0


@dataclass
class AuthState:
    fails: int = 0
    cooldown_until: float = 0.0
    idle_marks: list[float] = field(default_factory=list)


class AuthGate:
    def __init__(self, verify, *, max_fails: int = MAX_FAILS, cooldown_sec: float = COOLDOWN_SEC) -> None:
        self.verify = verify
        self.max_fails = int(max_fails)
        self.cooldown_sec = float(cooldown_sec)
        self.state = AuthState()

    # ------------------------------------------------------------------ 冷却
    def cooling(self, now: float) -> bool:
        if self.state.cooldown_until <= 0:
            return False
        if now >= self.state.cooldown_until:
            # 冷却结束：计数归零，允许重新尝试
            self.state.cooldown_until = 0.0
            self.state.fails = 0
            return False
        return True

    def remaining(self, now: float) -> float:
        if not self.cooling(now):
            return 0.0
        return max(0.0, self.state.cooldown_until - now)

    # ------------------------------------------------------------------ 提交
    def submit(self, text: str, now: float) -> str:
        """返回 ok / wrong / cooldown / empty；调用方据此更新界面。"""
        if self.cooling(now):
            return "cooldown"
        if not (text or "").strip():
            return "empty"
        if self.verify(text):
            self.state.fails = 0
            self.state.cooldown_until = 0.0
            return "ok"
        self.state.fails += 1
        if self.state.fails >= self.max_fails:
            self.state.fails = 0
            self.state.cooldown_until = now + self.cooldown_sec
            return "cooldown"
        return "wrong"


def idle_timed_out(last_activity: float, now: float, idle_sec: float = IDLE_SEC) -> bool:
    return (now - last_activity) >= float(idle_sec)


def shift_held() -> bool:
    """按住 Shift 启动 = 仅密码校验的降级路。验收用 TABBIT_GUARD_FORCE_DEGRADE=1 代替真按键。"""
    import os

    if os.environ.get("TABBIT_GUARD_FORCE_DEGRADE"):
        return True
    try:
        import ctypes

        return bool(ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000)
    except Exception:
        return False
