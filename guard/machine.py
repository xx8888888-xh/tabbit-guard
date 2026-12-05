"""计时状态机（纯逻辑，不依赖任何 GUI / Windows API，可完全单测）。

阶段：
  idle      浏览器不在跑，没有进行中的使用
  counting  浏览器在前台且用户在场，正在累计「本次使用」时间
  absent    浏览器暂时消失（窗口关掉/崩溃），仍在容忍期内，随时可能恢复
  interrupt 全屏打断界面正在展示（此时不累计）
  extend    用户选择了延长/锁定期续期，正在倒计时（到点再次打断）
  locked    点了「我去学习」之后的 5 分钟禁看期（浏览器只最小化、不关闭）

时间口径（与用户确认的语义一致）：
- **按本轮预算计时**：入口选好时长（30 分钟 / 1 小时 / 自定义）后从 0 累计真正在看的
  `watched`；`watched > interval_sec` 触发打断。倒计时/剩余额度恒等于
  `interval_sec - watched`（看 1 秒减 1 秒）；暂停时 `watched` 不增长，剩余额度冻结。
- 有效观看 = 浏览器在前台且未最小化；`presence.counts=True` 且去抖通过才累计；
  后台/最小化/锁屏/休眠只暂停计时，不算离开，回来接着减。
- `watch_log` 只是滑动窗口诊断账本（`window_watched` 日志/快照用），**不参与**倒计时与
  打断判定，避免旧记录滑出窗口时把剩余额度“回填”；自然打断时清空；
- **每个周期（两次自然打断之间）续期总时长 ≤5 分钟**：`cycle_cap_sec`；
- 点「我去学习」→ 进入 locked 5 分钟，期间不累计；开浏览器会看到倒计时/续期页；
- 锁定期内续期 N 分钟（≤本周期剩余额度）→ 变成 extend，到点再次打断；
- 浏览器消失超过 absent_end_sec 才算本次使用结束（崩溃重启 < 90s 视为同一次使用）；
- 多实例/多窗口只记一份时间（presence 是布尔量）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum

MAX_DT = 5.0  # 单次 tick 最多计入 5 秒，避免休眠/卡顿造成时间跳跃


class Phase(str, Enum):
    IDLE = "idle"
    COUNTING = "counting"
    ABSENT = "absent"
    INTERRUPT = "interrupt"
    EXTEND = "extend"
    LOCKED = "locked"
    AWAIT_PICK = "await_pick"   # 休息结束：浏览器压住不动，点开就问“这次看多久”


@dataclass
class TickResult:
    watched_delta: float = 0.0
    events: list[str] = field(default_factory=list)  # session_start / session_end / interrupt / session_resume / lock_end


@dataclass
class MachineConfig:
    interval_sec: float = 1200.0
    window_sec: float = 3600.0
    absent_end_sec: float = 90.0
    lock_sec: float = 300.0        # 「我去学习」后不可再看的时长
    mini_lock_sec: float = 30.0    # 看完立刻强制休息的时长（之后才允许“继续看”）
    cycle_cap_sec: float = 300.0   # 每个周期最多可续的时长

    @classmethod
    def from_config(cls, cfg) -> "MachineConfig":
        scale = float(getattr(cfg, "time_scale", 1.0) or 1.0)
        return cls(
            interval_sec=cfg.interval_sec,
            window_sec=getattr(cfg, "window_sec", 3600.0 * scale),
            absent_end_sec=float(cfg.absent_end_sec),
            lock_sec=getattr(cfg, "lock_sec", 300.0 * scale),
            mini_lock_sec=float(getattr(cfg, "mini_rest_sec", 30.0)) * scale,
            cycle_cap_sec=getattr(cfg, "cycle_extend_sec", 300.0 * scale),
        )


class GuardMachine:
    def __init__(self, cfg: MachineConfig, now: float = 0.0) -> None:
        self.cfg = cfg
        self.phase = Phase.IDLE
        self.session_active = False
        self.watched = 0.0            # 距上次打断结束的累计观看秒数（展示用）
        self.session_watched = 0.0    # 本次使用累计秒数
        self.watch_log: list[tuple[float, float]] = []  # 滑动窗口内的观看区间（单调秒）
        self.cycle_used = 0.0         # 本周期已授予的续期秒数（≤ cycle_cap_sec）
        self.extra_left = 0.0         # 延长剩余秒数
        self.lock_left = 0.0          # 禁看剩余秒数
        self.lock_kind = ""           # "" / "full"（5 分钟禁看）/ "mini"（30 秒强制休息）
        self.absent_sec = 0.0
        self.interrupts = 0           # 本次使用被打断次数
        self.extends = 0              # 本次使用延长次数（含锁定期续期）
        self.renewals = 0             # 锁定期续期次数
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

    def _window_sum(self, now: float) -> float:
        """滑动窗口内的观看秒数；顺带把落在窗口外的区间裁掉。"""
        cutoff = now - self.cfg.window_sec
        keep: list[tuple[float, float]] = []
        total = 0.0
        for a, b in self.watch_log:
            if b <= cutoff:
                continue
            a2 = max(a, cutoff)
            keep.append((a2, b))
            total += b - a2
        self.watch_log = keep
        return total

    def window_watched(self) -> float:
        return self._window_sum(self._now)

    def tick(self, now: float, present: bool, blocked: bool = False,
             counting: bool | None = None) -> TickResult:
        """推进一帧。

        `present`：浏览器窗口是否还在（最小化也算在）；决定会话生死。
        `counting`：此刻是否真的在前台可计时；决定是否累计。默认与 present 相同，
        兼容旧调用方。后台/最小化只暂停计时，不会结束会话，也不会触发“重新问时长”。
        """
        counting = present if counting is None else bool(counting)
        dt = min(max(now - self._now, 0.0), MAX_DT)
        self._now = max(self._now, now)
        res = TickResult()

        # 1) 使用会话生命周期：窗口还在就算同一次使用；前台与否只影响累计
        if present:
            if self.absent_sec > 0:
                self.absent_sec = 0.0
            if not self.session_active:
                self.session_active = True
                self.watched = 0.0
                self.session_watched = 0.0
                # 滑动 60 分钟账本与续期预算**跨会话保留**：只有自然打断才清账本；
                # 否则「看 10 分钟 → 走开 → 回来看 10 分钟」会永远凑不满 20 分钟，
                # 与「任意 60 分钟窗口内累计 >20 分钟」的口径矛盾。
                self.interrupts = 0
                self.extends = 0
                self.renewals = 0
                if self.phase == Phase.IDLE:
                    # 只在“未开始”时决定初态；AWAIT_PICK / LOCKED / INTERRUPT 等阶段不能被覆盖
                    self.phase = Phase.COUNTING if counting else Phase.ABSENT
                res.events.append("session_start")
            elif counting:
                if self.phase in (Phase.IDLE, Phase.ABSENT):
                    self.phase = Phase.COUNTING
                    res.events.append("session_resume")
            elif self.phase == Phase.COUNTING:
                # 切到后台/最小化：停表，但会话与滑动窗口账本都保留
                self.phase = Phase.ABSENT
        else:
            if self.session_active:
                self.absent_sec += dt
                if self.phase == Phase.COUNTING:
                    self.phase = Phase.ABSENT
                if self.absent_sec >= self.cfg.absent_end_sec:
                    res.events.append("session_end")
                    self.session_active = False
                    self.watched = 0.0
                    # 锁定期/延长/打断界面不因浏览器消失而提前结束：
                    # 锁定期按真实时间倒数，打断界面上的选择仍然有效。
                    if self.phase in (Phase.COUNTING, Phase.ABSENT):
                        self.phase = Phase.AWAIT_PICK

        # 2) 禁看期：按真实时间倒数，与浏览器是否在前台无关
        if self.phase == Phase.LOCKED:
            self.lock_left -= dt
            if self.lock_left <= 0.0:
                self.lock_left = 0.0
                kind = self.lock_kind
                self.lock_kind = ""
                if kind == "mini":
                    # 30 秒强制休息结束 → 回到打断页，此时才允许“继续看 5 分钟”
                    self.phase = Phase.INTERRUPT
                    res.events.append("mini_rest_end")
                else:
                    # 10 分钟强制休息结束：浏览器继续保持最小化，等用户点开时再问时长
                    self.phase = Phase.AWAIT_PICK
                    res.events.append("lock_end")
            return res

        if not counting or blocked:
            return res

        # 3) 累计：只在前台（counting=True）时推进账本；后台/最小化已在上一步停表
        if self.phase in (Phase.COUNTING, Phase.EXTEND):
            self.watched += dt
            self.session_watched += dt
            if self.watch_log and now - self.watch_log[-1][1] <= 1.0:
                a, _b = self.watch_log[-1]
                self.watch_log[-1] = (a, now)
            else:
                self.watch_log.append((now - dt, now))
            res.watched_delta = dt
            if self.phase == Phase.EXTEND:
                self.extra_left -= dt
                if self.extra_left <= 0.0:
                    # “继续看 5 分钟”用完 → 直接进 10 分钟强制休息（不再给选择/半分钟缓冲）
                    self.extra_left = 0.0
                    self.lock_left = self.cfg.lock_sec
                    self.lock_kind = "full"
                    self.phase = Phase.LOCKED
                    res.events.append("lock_begin")

        # 4) 本轮观看预算用满 → 打断。
        # 必须用“本次起算以来真正看过的秒数 watched”，不能用滑动窗口累计 `_window_sum`：
        # 窗口内的旧观看记录会随时间自然老化（每秒掉 1 秒），剩余时间会被“回填”，
        # 表现为倒计时卡住甚至越走越长，永远到不了 0。
        if self.phase == Phase.COUNTING and self.watched > self.cfg.interval_sec:
            self.fire_interrupt(now, res, natural=True)
        return res

    def fire_interrupt(self, now: float, res: TickResult | None = None, natural: bool = True) -> TickResult:
        self.phase = Phase.INTERRUPT
        self.interrupts += 1
        self.last_interrupt_at = now
        if natural:
            # 本轮预算已用掉：账本与续期预算一起归零，用户选择后从 0 起算
            self.watch_log = []
            self.cycle_used = 0.0
        if res is None:
            res = TickResult()
        res.events.append("interrupt")
        return res

    # ------------------------------------------------------------ 用户选择
    def remaining_cycle_allowance(self) -> float:
        return max(0.0, self.cfg.cycle_cap_sec - self.cycle_used)

    def resolve_extend(self, minutes: float, scale: float = 1.0) -> float:
        """打断页延长 minutes 分钟；返回实际授予秒数（受本周期 5 分钟总上限约束）。"""
        if self.phase != Phase.INTERRUPT:
            raise ValueError(f"当前阶段不可延长：{self.phase}")
        want = max(float(minutes), 0.05) * 60.0 * scale
        grant = min(want, self.remaining_cycle_allowance())
        if grant <= 0.0:
            return 0.0
        self.extra_left = grant
        self.cycle_used += grant
        self.watched = 0.0
        self.extends += 1
        # 延长必须真的进入 EXTEND：即使浏览器此刻不在（session_active=False），
        # 也不能落到 IDLE 让 extra_left 永远不倒数、用户“续了却没效果”。
        self.phase = Phase.EXTEND
        return grant

    def resolve_study(self) -> None:
        """「我去学习」：进入 5 分钟禁看期（浏览器只最小化、不关闭）。

        这算真的休息了一次：20 分钟账本与续期预算一起归零，锁定期结束后是新的周期。
        """
        if self.phase != Phase.INTERRUPT:
            raise ValueError(f"当前阶段不可确认离开：{self.phase}")
        self.watched = 0.0
        self.extra_left = 0.0
        self.watch_log = []
        self.cycle_used = 0.0
        self.lock_left = self.cfg.lock_sec
        self.lock_kind = "full"
        # 强制休息是硬约束：浏览器关了也照样倒数，不能因为 session_active=False
        # 落回 IDLE，否则 lock_left 永远不减、重新打开浏览器即可绕过。
        self.phase = Phase.LOCKED

    def start_mini_lock(self) -> float:
        """看完立刻强制休息 N 秒（mini_rest_sec），期间不能续期/继续看。

        结束后回到 INTERRUPT（打断页），这时用户才可以选“继续看 5 分钟”。
        返回实际休息秒数。
        """
        if self.phase != Phase.INTERRUPT:
            raise ValueError(f"当前阶段不可开始强制休息：{self.phase}")
        self.lock_left = max(0.0, float(self.cfg.mini_lock_sec))
        self.lock_kind = "mini"
        self.phase = Phase.LOCKED
        return self.lock_left

    def set_watch_limit(self, seconds: float, *, scale: float = 1.0) -> float:
        """本次监测的观看预算（入口选择 30 分钟 / 1 小时 / 自定义）。

        重新选时长 = 新的一轮预算：清空已看账本，从现在重新累计。
        `scale` 只给验收用的时间压缩（默认 1.0 = 真实秒）。

        打断页/强制休息/延长期间拒绝重置：否则入口只要重新过一遍密码就能把
        LOCKED、INTERRUPT、EXTEND 的剩余约束连同本周期续期额度一起清零。
        """
        if self.phase in (Phase.LOCKED, Phase.INTERRUPT, Phase.EXTEND):
            raise ValueError(f"当前阶段不可重新选择时长：{self.phase.value}")
        secs = max(300.0, min(float(seconds), 720.0 * 60.0))
        secs *= max(0.001, float(scale))
        self.cfg.interval_sec = secs
        self.cfg.window_sec = max(float(self.cfg.window_sec), secs)
        self.watch_log = []
        self.watched = 0.0
        self.cycle_used = 0.0
        self.extra_left = 0.0
        self.begin_watch()
        return secs

    def begin_watch(self) -> None:
        """用户确认时长 → 进入本轮的观看计数（浏览器随之允许打开/还原）。"""
        self.phase = Phase.COUNTING
        self.session_active = True
        self.absent_sec = 0.0
        self.session_watched = 0.0
        self.watched = 0.0
        self.lock_left = 0.0
        self.lock_kind = ""

    def renew_from_lock(self, minutes: float, scale: float = 1.0) -> float:
        """锁定期内续期：最多续到本周期 5 分钟额度用完。返回授予秒数（0 = 额度已用完）。"""
        if self.phase != Phase.LOCKED:
            raise ValueError(f"当前不在锁定期：{self.phase}")
        want = max(float(minutes), 0.0) * 60.0 * scale
        grant = min(want, self.remaining_cycle_allowance())
        if grant <= 0.0:
            return 0.0
        self.extra_left = grant
        self.cycle_used += grant
        self.renewals += 1
        self.extends += 1
        self.lock_left = 0.0
        self.phase = Phase.EXTEND if self.session_active else Phase.IDLE
        return grant

    def reset_session(self) -> None:
        self.session_active = False
        self.phase = Phase.IDLE
        self.watched = 0.0
        self.session_watched = 0.0
        self.watch_log = []
        self.cycle_used = 0.0
        self.extra_left = 0.0
        self.lock_left = 0.0
        self.absent_sec = 0.0

    # ---------------------------------------------------------------- 查询
    def state_code(self) -> str:
        """开发者退出日志用的状态码：NORMAL / BREAK / LOCK / EXTEND / EXHAUSTED。"""
        if self.phase == Phase.LOCKED:
            return "LOCK"
        if self.phase == Phase.EXTEND:
            return "EXTEND"
        if self.phase == Phase.INTERRUPT:
            return "EXHAUSTED" if self.remaining_cycle_allowance() <= 0 else "BREAK"
        return "NORMAL"

    def remaining_watch_sec(self) -> float | None:
        """当前还能看多久；后台/最小化暂停时也保留这个数，状态窗照常显示。

        一律用本轮已看 `watched`（暂停时不再增长）来算，保证看 1 秒就少 1 秒；
        不能用滑动窗口累计，否则旧记录会随时间排出窗口，剩余额度反而往上涨。
        """
        if self.phase in (Phase.COUNTING, Phase.ABSENT):
            return max(0.0, self.cfg.interval_sec - self.watched)
        if self.phase == Phase.EXTEND:
            return max(0.0, self.extra_left)
        return None

    def next_interrupt_in(self) -> float | None:
        if self.phase == Phase.COUNTING:
            return max(0.0, self.cfg.interval_sec - self.watched)
        if self.phase == Phase.EXTEND:
            return max(0.0, self.extra_left)
        if self.phase == Phase.LOCKED:
            return max(0.0, self.lock_left)
        return None

    def snapshot(self) -> dict:
        return {
            "phase": self.phase.value,
            "session_active": self.session_active,
            "watched": self.watched,
            "session_watched": self.session_watched,
            "watch_log": [[round(a, 3), round(b, 3)] for a, b in self.watch_log],
            "cycle_used": self.cycle_used,
            "extra_left": self.extra_left,
            "lock_left": self.lock_left,
            "lock_kind": self.lock_kind,
            "watch_limit_sec": self.cfg.interval_sec,
            "absent_sec": self.absent_sec,
            "interrupts": self.interrupts,
            "extends": self.extends,
            "renewals": self.renewals,
            "last_interrupt_at": self.last_interrupt_at,
        }

    def restore(self, snap: dict) -> None:
        """从 state.json 的 machine 快照恢复；任何坏字段都只回落默认值，绝不抛异常。

        state.json 可能被手工改坏、写到一半或被旧版本写入（null / 字符串 / 坏数组），
        这里逐字段兜底，避免 __init__ 阶段抛异常导致守门员根本起不来。
        """
        if not isinstance(snap, dict) or not snap:
            return

        def _f(key: str, default: float = 0.0) -> float:
            try:
                v = float(snap.get(key, default))
            except (TypeError, ValueError):
                return float(default)
            return v if math.isfinite(v) else float(default)

        def _i(key: str, default: int = 0) -> int:
            try:
                return int(snap.get(key, default))
            except (TypeError, ValueError, OverflowError):
                return int(default)

        try:
            self.phase = Phase(str(snap.get("phase", "idle")))
        except (ValueError, TypeError):
            self.phase = Phase.IDLE
        self.session_active = bool(snap.get("session_active", False))
        self.watched = max(0.0, _f("watched"))
        self.session_watched = max(0.0, _f("session_watched"))
        watch_log: list[tuple[float, float]] = []
        raw_log = snap.get("watch_log")
        if isinstance(raw_log, (list, tuple)):
            for pair in raw_log:
                try:
                    a, b = pair
                    a, b = float(a), float(b)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(a) and math.isfinite(b):
                    watch_log.append((a, b))
        self.watch_log = watch_log
        self.cycle_used = max(0.0, _f("cycle_used"))
        self.extra_left = max(0.0, _f("extra_left"))
        self.lock_left = max(0.0, _f("lock_left"))
        self.lock_kind = str(snap.get("lock_kind", "") or "")
        limit = _f("watch_limit_sec", -1.0)
        if limit > 0.0:
            self.cfg.interval_sec = limit
            self.cfg.window_sec = max(float(self.cfg.window_sec), limit)
        self.absent_sec = max(0.0, _f("absent_sec"))
        self.interrupts = max(0, _i("interrupts"))
        self.extends = max(0, _i("extends"))
        self.renewals = max(0, _i("renewals"))
        self.last_interrupt_at = snap.get("last_interrupt_at")
        if self.phase == Phase.INTERRUPT:
            # 打断界面不可能跨进程存活，恢复时回到计数态
            self.phase = Phase.COUNTING if self.session_active else Phase.IDLE
            self.lock_kind = ""
