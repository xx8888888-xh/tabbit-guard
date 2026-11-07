"""计时状态机（纯逻辑，不依赖任何 GUI / Windows API，可完全单测）。

阶段：
  idle      浏览器不在跑，没有进行中的使用
  counting  浏览器在跑，正在累计「本次使用」时间
  absent    浏览器暂时消失（窗口关掉/崩溃），仍在容忍期内，随时可能恢复
  interrupt 全屏打断界面正在展示（此时不累计）
  extend    用户选择了延长，正在倒计时（到点再次打断）

时间口径：
- 只有 presence.counts=True 且未处于打断界面时才累计；
- 到 interval 触发打断；用户做出选择后 watched 归零，重新从 20 分钟起算；
- 延长 N 分钟 = 隐藏界面、N 分钟后再次打断；
- 浏览器消失超过 absent_end_sec 才算本次使用结束（崩溃重启 < 90s 视为同一次使用，不清零）；
- 多实例/多窗口只记一份时间（presence 是布尔量）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

MAX_DT = 5.0  # 单次 tick 最多计入 5 秒，避免休眠/卡顿造成时间跳跃


class Phase(str, Enum):
    IDLE = "idle"
    COUNTING = "counting"
    ABSENT = "absent"
    INTERRUPT = "interrupt"
    EXTEND = "extend"


@dataclass
class TickResult:
    watched_delta: float = 0.0
    events: list[str] = field(default_factory=list)  # session_start / session_end / interrupt / session_resume


@dataclass
class MachineConfig:
    interval_sec: float = 1200.0
    absent_end_sec: float = 90.0

    @classmethod
    def from_config(cls, cfg) -> "MachineConfig":
        return cls(interval_sec=cfg.interval_sec, absent_end_sec=float(cfg.absent_end_sec))


class GuardMachine:
    def __init__(self, cfg: MachineConfig, now: float = 0.0) -> None:
        self.cfg = cfg
        self.phase = Phase.IDLE
        self.session_active = False
        self.watched = 0.0            # 距上次打断结束的累计观看秒数
        self.session_watched = 0.0    # 本次使用累计秒数
        self.extra_left = 0.0         # 延长剩余秒数
        self.absent_sec = 0.0
        self.interrupts = 0           # 本次使用被打断次数
        self.extends = 0              # 本次使用延长次数
        self._now = now
        self.last_interrupt_at: float | None = None

    # ------------------------------------------------------------------ tick
    def skip_until(self, now: float) -> None:
        """把“界面挡着/系统暂停”这段已经过去的时间封账，不计入新阶段。

        场景：点延长那一刻要先关掉全屏层，机器慢时这一步会卡 1–2 秒；如果不封账，
        这段卡顿会被算进刚授予的延长里，导致“选了 5 分钟只得到 3 分钟”。
        """
        if now > self._now:
            self._now = now

    def tick(self, now: float, present: bool, blocked: bool = False) -> TickResult:
        dt = min(max(now - self._now, 0.0), MAX_DT)
        self._now = max(self._now, now)
        res = TickResult()

        # 1) 使用会话生命周期
        if present:
            if self.absent_sec > 0:
                self.absent_sec = 0.0
            if not self.session_active:
                self.session_active = True
                self.watched = 0.0
                self.session_watched = 0.0
                self.interrupts = 0
                self.extends = 0
                self.phase = Phase.COUNTING
                res.events.append("session_start")
            elif self.phase in (Phase.IDLE, Phase.ABSENT):
                self.phase = Phase.COUNTING
                res.events.append("session_resume")
        else:
            if self.session_active:
                self.absent_sec += dt
                if self.phase == Phase.COUNTING:
                    self.phase = Phase.ABSENT
                if self.absent_sec >= self.cfg.absent_end_sec:
                    res.events.append("session_end")
                    self.session_active = False
                    self.phase = Phase.IDLE
                    self.watched = 0.0
                    self.extra_left = 0.0
            return res

        if blocked:
            return res

        # 2) 累计
        if self.phase in (Phase.COUNTING, Phase.EXTEND):
            self.watched += dt
            self.session_watched += dt
            res.watched_delta = dt
            if self.phase == Phase.EXTEND:
                self.extra_left -= dt
                if self.extra_left <= 0.0:
                    self.extra_left = 0.0
                    self.fire_interrupt(now, res)

        # 3) 到点打断
        if self.phase == Phase.COUNTING and self.watched >= self.cfg.interval_sec:
            self.fire_interrupt(now, res)
        return res

    def fire_interrupt(self, now: float, res: TickResult | None = None) -> TickResult:
        self.phase = Phase.INTERRUPT
        self.interrupts += 1
        self.last_interrupt_at = now
        if res is None:
            res = TickResult()
        res.events.append("interrupt")
        return res

    # ------------------------------------------------------------ 用户选择
    def resolve_extend(self, minutes: float, scale: float = 1.0) -> float:
        """延长 minutes 分钟；返回本次延长的秒数（已按 time_scale 缩放）。"""
        if self.phase != Phase.INTERRUPT:
            raise ValueError(f"当前阶段不可延长：{self.phase}")
        sec = max(float(minutes), 0.05) * 60.0 * scale
        self.extra_left = sec
        self.watched = 0.0
        self.extends += 1
        self.phase = Phase.EXTEND if self.session_active else Phase.IDLE
        return sec

    def resolve_study(self) -> None:
        if self.phase != Phase.INTERRUPT:
            raise ValueError(f"当前阶段不可确认离开：{self.phase}")
        self.watched = 0.0
        self.extra_left = 0.0
        self.phase = Phase.COUNTING if self.session_active else Phase.IDLE

    def reset_session(self) -> None:
        self.session_active = False
        self.phase = Phase.IDLE
        self.watched = 0.0
        self.session_watched = 0.0
        self.extra_left = 0.0
        self.absent_sec = 0.0

    # ---------------------------------------------------------------- 查询
    def next_interrupt_in(self) -> float | None:
        if self.phase == Phase.COUNTING:
            return max(0.0, self.cfg.interval_sec - self.watched)
        if self.phase == Phase.EXTEND:
            return max(0.0, self.extra_left)
        return None

    def snapshot(self) -> dict:
        return {
            "phase": self.phase.value,
            "session_active": self.session_active,
            "watched": self.watched,
            "session_watched": self.session_watched,
            "extra_left": self.extra_left,
            "absent_sec": self.absent_sec,
            "interrupts": self.interrupts,
            "extends": self.extends,
            "last_interrupt_at": self.last_interrupt_at,
        }

    def restore(self, snap: dict) -> None:
        if not snap:
            return
        try:
            self.phase = Phase(snap.get("phase", "idle"))
        except ValueError:
            self.phase = Phase.IDLE
        self.session_active = bool(snap.get("session_active", False))
        self.watched = float(snap.get("watched", 0.0))
        self.session_watched = float(snap.get("session_watched", 0.0))
        self.extra_left = float(snap.get("extra_left", 0.0))
        self.absent_sec = float(snap.get("absent_sec", 0.0))
        self.interrupts = int(snap.get("interrupts", 0))
        self.extends = int(snap.get("extends", 0))
        self.last_interrupt_at = snap.get("last_interrupt_at")
        if self.phase == Phase.INTERRUPT:
            # 打断界面不可能跨进程存活，恢复时回到计数态
            self.phase = Phase.COUNTING if self.session_active else Phase.IDLE
