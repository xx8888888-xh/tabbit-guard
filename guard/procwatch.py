"""进程层补漏（授权票据模型）。

**入口层是强制层，进程层是补漏层；任何判断不确定时默认放行，永不杀进程。**

- 授权票据只存在内存里：(单调时间戳, 浏览器 exe 规范化路径, 有效期)。
- 只有在「新根进程 + exe 完全一致 + 有效期内 + 父链不含 --type=/更新器/崩溃上报」同时满足时，
  才记 `gate_ticket_ok`；其余一律记 `gate_bypass_seen` 并放行。
- 本模块没有任何终止进程的调用；漏杀是刻意取舍。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .detect import exe_path as pid_exe
from .detect import normalize_process_name, sample_processes

TTL_SEC = 120.0
UPDATER_HINTS = ("updater", "setup", "install", "crashpad", "crashreport", "werfault")


def norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path)) if path else ""


@dataclass
class Ticket:
    exe: str
    expires_at: float
    used: bool = False

    def alive(self, now: float) -> bool:
        return (not self.used) and now <= self.expires_at


@dataclass
class ProcWatch:
    cfg: object
    ttl: float = TTL_SEC
    known: set[int] = field(default_factory=set)
    ticket: Ticket | None = None
    authorized: int = 0
    bypass: int = 0
    last_event: dict | None = None

    def names(self) -> set[str]:
        return {normalize_process_name(n) for n in self.cfg.process_names}

    def prime(self, now: float | None = None) -> int:
        """守门员启动时把已经在跑的进程登记为“祖父进程”，绝不打扰。"""
        self.known = {p.pid for p in sample_processes()}
        return len(self.known)

    def grant(self, exe: str, now: float, ttl: float | None = None) -> dict:
        self.ticket = Ticket(norm(exe), now + float(ttl or self.ttl))
        return {"exe": self.ticket.exe, "ttl": float(ttl or self.ttl)}

    def status(self, now: float) -> dict:
        t = self.ticket
        return {
            "ticket": None if t is None else {"exe": t.exe, "expires_in": round(max(0.0, t.expires_at - now), 1),
                                              "used": t.used},
            "authorized": self.authorized,
            "bypass": self.bypass,
            "last": self.last_event,
            "known": len(self.known),
        }

    def _upstream_hint(self, procs: dict[int, object], pid: int) -> bool:
        """父链里出现更新器/崩溃上报可执行文件名 → 不算“被授权的正常启动”。"""
        seen = set()
        cur = pid
        while cur and cur not in seen:
            seen.add(cur)
            p = procs.get(cur)
            if p is None:
                break
            name = (getattr(p, "name", "") or "").lower()
            if any(h in name for h in UPDATER_HINTS):
                return True
            cur = int(getattr(p, "parent", 0) or 0)
        return False

    def observe(self, now: float) -> list[dict]:
        """返回本轮的补漏事件（只记日志，不改变任何进程的生死）。"""
        procs = sample_processes()
        by_pid = {p.pid: p for p in procs}
        names = self.names()
        group = {p.pid for p in procs if normalize_process_name(p.name) in names}
        roots = {pid for pid in group if int(getattr(by_pid.get(pid), "parent", 0) or 0) not in group}
        new_roots = roots - self.known
        # 只保留“当前还在跑”的进程：PID 会被系统复用，旧集合只增不减会把新的
        # 浏览器根进程误当成“启动时就在的祖父进程”，导致漏记 gate_ticket/bypass。
        self.known = {p.pid for p in procs}
        events: list[dict] = []
        for pid in sorted(new_roots):
            exe = by_pid[pid].exe or pid_exe(pid)
            path = norm(exe)
            t = self.ticket
            ticket_ok = bool(t and t.alive(now) and path and path == t.exe)
            hint = self._upstream_hint(by_pid, pid)
            if ticket_ok and not hint:
                t.used = True
                self.authorized += 1
                ev = {"type": "gate_ticket_ok", "pid": pid, "exe": exe}
            else:
                self.bypass += 1
                reason = "ticket_used_or_expired" if t else "no_ticket"
                if hint:
                    reason = "updater_or_crash"
                ev = {"type": "gate_bypass_seen", "pid": pid, "exe": exe, "reason": reason}
            self.last_event = ev
            events.append(ev)
        return events
