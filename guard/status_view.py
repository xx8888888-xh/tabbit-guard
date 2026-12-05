"""状态窗要显示的两行字（纯逻辑，不依赖 Tk，方便单测）。

规则：
  · 正在看（counting / extend）→ 大字是“还有多久强制休息”的倒计时；
  · 其他阶段 → 大字是当前状态（休息中 / 等选择 / 浏览器不在前台…）；
  · 暂停/锁屏 → 明确写“已暂停”，不显示会误导的倒计时。
"""
from __future__ import annotations

from .machine import Phase
from .store import human_duration, mmss


def status_text(machine, *, paused: bool = False, suspended: bool = False) -> tuple[str, str]:
    """返回 (大字, 说明)。数值直接读状态机当前值，状态窗每秒多次刷新。"""
    if paused or suspended:
        left = machine.remaining_watch_sec()
        detail = "计时暂停中，恢复后继续累计"
        if left is not None:
            detail = f"计时暂停中；恢复后还能看 {mmss(left)}"
        return ("已暂停", detail)

    phase = machine.phase
    if phase is Phase.COUNTING:
        left = machine.next_interrupt_in()
        return (f"距离强制休息 {mmss(left or 0)}",
                f"本轮已看 {mmss(machine.session_watched)}")
    if phase is Phase.EXTEND:
        return (f"继续看剩余 {mmss(machine.extra_left)}",
                f"用完立即强制休息 {human_duration(machine.cfg.lock_sec)}")
    if phase is Phase.LOCKED:
        if machine.lock_kind == "mini":
            return (f"冷静休息 {mmss(machine.lock_left)}",
                    "浏览器已收在任务栏；休息结束才能选择继续看")
        return (f"强制休息 {mmss(machine.lock_left)}",
                "浏览器保持最小化；结束后点开它才会问这次看多久")
    if phase is Phase.INTERRUPT:
        return ("该停一下了", "在提醒页选“继续看 5 分钟”，或直接去休息")
    if phase is Phase.AWAIT_PICK:
        return ("休息已结束", "浏览器仍收在任务栏；点开它会先问你这次看多久")
    if phase is Phase.ABSENT:
        left = machine.remaining_watch_sec()
        detail = f"本轮已看 {mmss(machine.session_watched)}"
        if left is not None:
            detail += f"；回到浏览器还能看 {mmss(left)}"
        return ("暂停计时", detail)
    return ("未开始", "点开浏览器时会先问你这次看多久")


def avail_text(machine, *, paused: bool = False, suspended: bool = False) -> str:
    """“还有多少时间能观看”：休息中就是还要等多久，其余阶段直说现在就能看。"""
    if paused or suspended:
        left = machine.remaining_watch_sec()
        if left is not None:
            return f"可观看：恢复后还能看 {mmss(left)}"
        return "可观看：恢复计时后即可继续"
    phase = machine.phase
    if phase is Phase.COUNTING:
        return f"可观看：还能看 {mmss(machine.next_interrupt_in() or 0)}"
    if phase is Phase.EXTEND:
        return f"可观看：还能看 {mmss(machine.extra_left)}"
    if phase is Phase.LOCKED:
        return f"可观看：还需等待 {mmss(machine.lock_left)}"
    if phase is Phase.INTERRUPT:
        return "可观看：现在就可以（选“继续看 5 分钟”）"
    if phase is Phase.AWAIT_PICK:
        return "可观看：现在就可以（点开浏览器确认时长）"
    if phase is Phase.ABSENT:
        left = machine.remaining_watch_sec()
        if left is not None:
            return f"可观看：回到浏览器还能看 {mmss(left)}"
        return "可观看：现在就可以（回到浏览器即继续）"
    return "可观看：现在就可以（点开浏览器确认时长）"
