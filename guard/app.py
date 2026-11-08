"""程序主控：检测 → 状态机 → 全屏打断 → 三问退出。"""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from typing import Callable

from . import clock
from .cooldown import ExitReason, classify_quiz_exit, quit_blob, state_blob
from .config import Config, ConfigWatcher, save_config
from .detect import Presence, SystemPresenceSource
from .ipc import ControlServer
from .machine import GuardMachine, MachineConfig, Phase
from .questions import QUESTIONS, QuitGate, quiz_good
from .procwatch import ProcWatch
from .store import ANSWER_LABELS, Store, human_duration, local_date
from .ui import art
from .ui.art import build_interrupt_scene, build_quit_scene
from .ui.overlay import FullscreenOverlay
from .ui.web_overlay import WebOverlay, create_overlay, create_web_overlay, webview2_version

TICK_MS = 500
FLUSH_EVERY = 10.0


class GuardApp:
    def __init__(self, root: tk.Tk, cfg: Config, store: Store,
                 presence_source=None, test_mode: bool = False,
                 selfcheck: dict | None = None) -> None:
        self.root = root
        self.cfg = cfg
        self.store = store
        self.test_mode = test_mode
        self.selfcheck = selfcheck or {}
        # 真渲染自检没过（字体没加载 / 已知中文串画不出字形 / 视口不对）：
        # 主题界面整体禁用，宁可什么都不弹，也不弹乱码。退化成最小安全界面。
        self.ui_safe = not bool(self.selfcheck.get("render_ok", True))
        self._safe_notice_shown = False
        self._interrupt_shown_at = 0.0
        self.source = presence_source or SystemPresenceSource(cfg)
        self.machine = GuardMachine(MachineConfig.from_config(cfg), now=time.monotonic())
        self.gate = QuitGate()
        self.procwatch = ProcWatch(cfg)   # 进程层补漏：只记日志、永不杀进程
        self.overlay: object | None = None
        self.overlay_count = 0           # 累计打开次数（验收：每次打断只应 +1）
        self._overlay_building = False   # 后台正在拉起 WebView2 宿主（tick 视为阻塞，避免重复触发）
        self._prev_foreground = 0        # 打断前的前台窗口，收起后还给它
        self._overlay_kind = ""          # interrupt / lock（锁定期倒计时页）
        self._overlay_title = ""         # 最近一次下发的标题（运行期编码证据用）
        # 去抖：连续 N 个 0.5s 采样同一状态才算数（cfg.focus_debounce_sec，默认 1 秒 = 2 个采样）
        self._count_streak = 0
        self._unfocus_streak = 0
        self._count_ready = False
        self._lock_shown_left: int | None = None
        self._web_warm: object | None = None
        self._warm_lock = threading.Lock()
        self._warm_started = False
        self._warm_busy = False
        self._warm_event = threading.Event()
        self.gate_window: object | None = None
        self.gate_open = False
        self.quiz_answers: dict | None = None
        self._quiz_recorded = False
        self._gate_return_to_overlay = False
        self._pending_watch = 0.0
        self._last_flush = time.monotonic()
        self._last_tick = time.monotonic()
        self._last_wall = clock.wall_now()
        self.clock_jump: dict | None = None   # 最近一次系统时钟跳变（仅记录，不参与计时）
        self._last_status = Presence()
        self._quitting = False
        self.paused = False
        # 锁屏/休眠期间暂停计时（恢复后继续）；由 syspower 的 Win32 监听投递事件
        self.suspended = False
        self.suspend_reason = ""
        self.power_events: "queue.Queue[dict]" = queue.Queue()
        self.power_listener = None
        self.watcher = ConfigWatcher(
            self.store.config_path,
            on_error=lambda detail: self.store.log("config_invalid", detail=detail))
        self._last_theme_check = 0.0
        self._theme_light: bool | None = None
        self.day_window = None
        # 退出标记：并入每次 _save_state 的 blob，避免被下一次 tick 覆盖掉
        self.quit_at = 0.0
        self.quit_reason = ""
        self.no_auto_resurrect = False
        self._quit_source = ""
        self.commands: "queue.Queue[dict]" = queue.Queue()
        self.tray = None
        self.panel = None
        self.last_export: dict | None = None
        self.diagnostics_note = ""
        self.log = logging.getLogger("tabbit.guard")
        self.server: ControlServer | None = None
        self._job = None
        self.on_state_change: Callable[[], None] | None = None
        self._restore()

    # ------------------------------------------------------------- 生命周期
    def _restore(self) -> None:
        snap = self.store.load_state()
        if not snap:
            return
        gap = clock.wall_now() - float(snap.get("saved_epoch", 0))
        if gap <= max(5, self.cfg.absent_end_sec) and snap.get("session_active"):
            self.machine.restore(snap.get("machine", {}))
            # 避免把“上次已打断但没选择”的界面恢复出来
            if self.machine.phase == Phase.INTERRUPT:
                self.machine.phase = Phase.COUNTING

    def start(self, with_panel: bool = True) -> None:
        self.server = ControlServer(self._handle_command, self.store.dir)
        self.server.start_server()
        self.procwatch.prime(time.monotonic())
        self.log.info("启动：数据目录=%s 后端=%s 自检=%s 冻结=%s",
                      self.store.dir, self.cfg.overlay_backend,
                      (self.selfcheck or {}).get("summary", "未运行"), getattr(sys, "frozen", False))
        self.store.log("app_start", frozen=bool(getattr(sys, "frozen", False)),
                       panel=bool(with_panel), pid=os.getpid())
        if self.ui_safe:
            code = self.selfcheck.get("code") or "SC_UNKNOWN"
            self.store.log("ui_safe_only", code=code, summary=self.selfcheck.get("summary", ""))
            self.log.warning("渲染自检未通过（%s）：主题界面已禁用，改用最小安全界面", code)
            self._notify("界面已降级",
                         f"渲染自检没通过（{code}），这次只能用系统字体的安全界面，不显示主题界面。")
        # 守门员真的起来了（手动启动或冷却到期后的拉起）：清掉上次退出标记。
        # 不清的话 state.json 里旧的 quit_at 会继续拦住下一次入口。
        self.quit_at = 0.0
        self.quit_reason = ""
        self.no_auto_resurrect = False
        self._save_state()
        try:
            from .ui.tray import Tray
            self.tray = Tray(self)
            self.tray.start()
        except Exception:
            self.tray = None  # 托盘失败不影响主功能
        self._start_power_listener()
        if with_panel:
            self.open_panel()
        self._job = self.root.after(TICK_MS, self._tick)

    def _start_power_listener(self) -> None:
        """订阅 WM_POWERBROADCAST / WTS_SESSION_LOCK：失败只降级，不影响计时。"""
        try:
            from .syspower import PowerListener

            self.power_listener = PowerListener(
                lambda kind, source: self.power_events.put({"kind": kind, "source": source}))
            ok = bool(self.power_listener.start())
            self.store.log("power_listener", ok=ok)
            if not ok:
                print("[power] 系统电源/锁屏监听不可用（锁屏暂停仅在测试命令下可验证）", flush=True)
        except Exception as exc:
            self.power_listener = None
            print(f"[power] 监听启动失败：{exc}", flush=True)

    def _handle_command(self, cmd: dict) -> dict:
        """控制通道在线程里被调用，只把命令塞进队列，由 Tk 主线程执行。"""
        name = (cmd or {}).get("cmd", "")
        if name == "status":
            return self.status()
        if name == "auth_unlock":
            # 入口进程验过密码后告诉守门员“这次启动已授权”；只传路径 + 有效期，不传密码
            info = self.procwatch.grant(str(cmd.get("exe") or ""), time.monotonic(),
                                        float(cmd.get("ttl") or 120.0))
            self.store.log("auth_unlock", exe=info["exe"], ttl=info["ttl"])
            return {"ok": True, **info}
        if name == "mem":
            return self.mem_report()
        if name in ("overlay_rect", "overlay_metrics"):
            ov = self.overlay
            fn = getattr(ov, "element_rect" if name == "overlay_rect" else "metrics", None)
            if ov is None or fn is None:
                return {"ok": False, "error": "no_overlay"}
            try:
                if name == "overlay_rect":
                    return {"ok": True, "rect": fn(str(cmd.get("selector", "")))}
                return {"ok": True, "metrics": fn()}
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.commands.put(cmd)
        return {"ok": True, "queued": name}

    def poll_commands(self) -> None:
        while True:
            try:
                cmd = self.commands.get_nowait()
            except queue.Empty:
                return
            name = cmd.get("cmd")
            try:
                if name == "panel":
                    self.open_panel()
                elif name == "summary":
                    self.open_summary()
                elif name == "choose_background":
                    self.choose_background()
                elif name == "export_diagnostics":
                    self.export_diagnostics(cmd.get("dir"), days=int(cmd.get("days") or 7))
                elif name == "interrupt":
                    self.debug_interrupt()
                elif name == "overlay_ready":
                    self._attach_overlay(cmd.get("overlay"), cmd.get("spec") or {},
                                         cmd.get("scene_factory"), cmd.get("kind") or "interrupt")
                elif name == "quit":
                    self.request_quit("remote")
                elif name == "power_event" and self.test_mode:
                    # 验收用：不真的锁屏/休眠，走同一条状态切换路径
                    self.apply_power_event(str(cmd.get("kind", "")), source="simulated")
                elif name == "clock_jump" and self.test_mode:
                    # 验收用：模拟 w32time 校时造成的墙钟跳变（计时仍走单调时钟）
                    clock.inject_jump(float(cmd.get("seconds") or 0))
                elif name == "set_presence" and self.test_mode:
                    if hasattr(self.source, "present"):
                        self.source.present = bool(cmd.get("value"))
                elif name == "shutdown_force" and self.test_mode:
                    self.shutdown(force=True)
                elif name == "overlay_action":
                    if self.overlay:
                        self.on_overlay_action(cmd.get("key", ""))
                elif name == "overlay_click":
                    if self.overlay:
                        self.overlay.click_button(cmd.get("key", ""))
                elif name == "gate_click":
                    if self.gate_window:
                        self.gate_window.click_button(cmd.get("key", ""))
            except Exception:
                traceback.print_exc()

    # ----------------------------------------------------------------- 计时
    def _tick(self) -> None:
        try:
            if self._quitting:
                # 退出收尾在后台线程做；主线程只等“销毁窗口”这一条命令，避免界面假死
                self._poll_quit()
                return
            self.poll_commands()
            self._drain_power()
            self._maybe_reload_config()
            self._maybe_follow_theme()
            now = time.monotonic()
            wall = clock.wall_now()
            jump = clock.detect_jump(self._last_wall, wall, self._last_tick, now)
            if jump is not None:
                # 墙钟被校时跳变：只记录，计时继续按单调时钟走（不打断、不清零）
                jump.update({"phase": self.machine.phase.value, "watched": round(self.machine.watched, 1),
                             "extra_left": round(self.machine.extra_left, 1)})
                self.clock_jump = jump
                self.store.log("clock_jump", **jump)
                self.log.warning("系统时钟跳变 %+d 秒（%s），计时按单调时钟继续：已累计 %.1fs",
                                 round(jump["delta_seconds"]), jump["direction"], self.machine.watched)
            self._last_wall = wall
            lag = now - self._last_tick
            self._last_tick = now
            presence = self.source.poll()
            self._last_status = presence
            self.procwatch.cfg = self.cfg
            try:
                for ev in self.procwatch.observe(now):
                    kind = ev.get("type", "gate_proc")
                    self.store.log(kind, **{k: v for k, v in ev.items() if k != "type"})
            except Exception:
                pass
            # 去抖：presence.counts 每 0.5s 采一次，连续 focus_debounce_sec（默认 1.0s = 2 个采样）
            # 同一状态才切换，避免 Alt-Tab / 切窗口抖动产生秒级碎片账。
            raw_counts = bool(presence.counts and not self.paused and not self.suspended)
            need = max(1, int(round(float(self.cfg.focus_debounce_sec) / (TICK_MS / 1000.0))))
            if raw_counts:
                self._count_streak += 1
                self._unfocus_streak = 0
            else:
                self._unfocus_streak += 1
                self._count_streak = 0
            if self._count_ready:
                if self._unfocus_streak >= need:
                    self._count_ready = False
                    self.store.log("count_pause", after_unfocused=need)
            elif self._count_streak >= need:
                self._count_ready = True
                self.store.log("count_resume", after_focused=need)

            lock_layer = self.machine.phase == Phase.LOCKED
            # 锁定期倒计时页不算“挡着计时”：锁定期按真实时间倒数，关掉页面也不会偷时间
            was_blocked = (self.paused or self.suspended or self.gate_open or self._overlay_building
                           or (self.overlay is not None and not lock_layer))
            if was_blocked:
                # 界面挡着/系统暂停的这段时间本来就不计时：动作生效前先封账，
                # 免得“关闭界面那一下”的卡顿把刚授予的延长/新阶段吃掉。
                self.machine.skip_until(now)
            self._drain_overlay_actions()
            # 不置顶之后的新漏洞：用户把浏览器切回前台继续看 = 不理会提醒。
            # 打断界面本身不计时，若不收口就等于“关掉提醒即可无限看”。
            # 超过 interrupt_ignore_sec（默认 30s）仍在看，按“我去学习”处理（最小化 + 5 分钟锁定）。
            if (self.machine.phase == Phase.INTERRUPT and self.overlay is not None
                    and self._overlay_kind == "interrupt"
                    and float(getattr(self.cfg, "interrupt_ignore_sec", 0.0) or 0.0) > 0
                    and presence.foreground
                    and (now - self._interrupt_shown_at) >= float(self.cfg.interrupt_ignore_sec)):
                self.store.log("interrupt_ignored",
                               seconds=round(now - self._interrupt_shown_at, 1),
                               phase=self.machine.phase.value, browser_foreground=True,
                               threshold=float(self.cfg.interrupt_ignore_sec))
                self.study_flow(reason="ignored")
            blocked = (self.paused or self.suspended or self.gate_open or self._overlay_building
                       or (self.overlay is not None and not lock_layer))
            if lag >= 1.5:
                # 主线程被短时卡住（冷启动/系统繁忙）：记下来，排查“打断晚到几秒”只靠这个
                self.store.log("tick_lag", seconds=round(lag, 2), phase=self.machine.phase.value,
                               blocked=blocked)
            res = self.machine.tick(now, self._count_ready and not self.paused and not self.suspended, blocked)

            if res.watched_delta > 0:
                self._pending_watch += res.watched_delta

            for evt in res.events:
                if evt == "session_start":
                    self.store.log("session_start", title=presence.title, pids=list(presence.pids), reason=presence.reason)
                    self._flush_watch()
                elif evt == "session_end":
                    self._flush_watch()
                    self.store.log("session_end", seconds=round(self.machine.session_watched, 1))
                elif evt == "interrupt":
                    self.show_interrupt()
                elif evt == "lock_end":
                    self._finish_lock_period()
                elif evt == "session_resume":
                    self.store.log("session_resume")

            # 锁定期内用户点开浏览器（前台 + 活跃）→ 立刻挡住，给倒计时/续期页。
            # 已经显示时按整秒刷新剩余时间；倒计时归零由 lock_end 收层。
            if self.machine.phase == Phase.LOCKED:
                if self.overlay is not None and self._overlay_kind == "lock":
                    left = int(self.machine.lock_left)
                    if left != getattr(self, "_lock_shown_left", None):
                        self._lock_shown_left = left
                        if hasattr(self.overlay, "update_spec"):
                            try:
                                self.overlay.update_spec(self.lock_spec())
                            except Exception:
                                pass
                elif (presence.foreground and presence.active and not self.gate_open
                      and not self._overlay_building):
                    self.show_lock()

            # 提前 45s 预热（真机：到点前 45s 拉起 WebView2，正常 1–3s 完成；机器繁忙时也能赶在
            # 打断前就绪，避免到点时主线程被冷启动卡住）。不在计时/无 Tabbit 时预热，收起即销毁。
            remain = self.machine.next_interrupt_in()
            if (self.cfg.prewarm and remain is not None and remain <= 45
                    and self.overlay is None and not self.gate_open):
                self._warm_started = True
                self._ensure_prewarm()

            if now - self._last_flush >= FLUSH_EVERY:
                self._flush_watch()
            self._save_state()
            if self.on_state_change:
                self.on_state_change()
        except Exception:
            traceback.print_exc()
        finally:
            if not self._quitting:
                self._job = self.root.after(TICK_MS, self._tick)

    def _flush_watch(self) -> None:
        if self._pending_watch > 0.2:
            self.store.log("watch", seconds=round(self._pending_watch, 3))
            self._pending_watch = 0.0
        self._last_flush = time.monotonic()

    # ------------------------------------------------------- 系统事件 / 热更新
    def _drain_power(self) -> None:
        while True:
            try:
                ev = self.power_events.get_nowait()
            except queue.Empty:
                return
            self.apply_power_event(str(ev.get("kind", "")), str(ev.get("source", "win32")))

    def apply_power_event(self, kind: str, source: str = "win32") -> None:
        """锁屏/休眠 → 暂停计时；解锁/恢复 → 继续（剩余时间保持）。

        Win32 真实事件与验收模拟事件走同一条路径，保证测过的就是跑的。
        """
        if kind in ("lock", "suspend"):
            if self.suspended and self.suspend_reason == kind:
                return
            self._flush_watch()  # 先把已经看过的时间结算，再冻结
            self.suspended = True
            self.suspend_reason = kind
            self.store.log("system_pause", reason=kind, source=source,
                           since_break=round(self.machine.watched, 1))
            self._save_state()
        elif kind in ("unlock", "resume"):
            if not self.suspended:
                return
            prev = self.suspend_reason
            self.suspended = False
            self.suspend_reason = ""
            self.store.log("system_resume", reason=prev, source=source,
                           since_break=round(self.machine.watched, 1))
            self._save_state()

    def _maybe_reload_config(self) -> None:
        """配置文件改了自动生效（不重启）：下一轮剩余时间按新间隔重算。"""
        new = self.watcher.poll()
        if new is None:
            return
        old = self.cfg.interval_min
        self.cfg = new.normalized()
        if hasattr(self.source, "cfg"):
            self.source.cfg = self.cfg
        elif hasattr(self.source, "_cfg"):
            self.source._cfg = self.cfg
        self.machine.cfg = MachineConfig.from_config(self.cfg)
        remain = self.machine.next_interrupt_in()
        self.store.log("config_reload", interval_min=self.cfg.interval_min, previous_interval_min=old,
                       grace_min=self.cfg.grace_min, time_scale=self.cfg.time_scale,
                       next_interrupt_in=None if remain is None else round(remain, 1))
        self._notify("设置已更新", f"打断间隔 {self.cfg.interval_min:g} 分钟，下一轮即刻生效")

    def _maybe_follow_theme(self) -> None:
        """跟随 Windows 浅/深色，自动切换托盘图标（每 20 秒查一次注册表）。"""
        now = time.monotonic()
        if now - self._last_theme_check < 20:
            return
        self._last_theme_check = now
        try:
            from .ui import icons

            light = icons.system_uses_light_theme()
        except Exception:
            return
        if light != self._theme_light:
            self._theme_light = light
            if self.tray is not None:
                try:
                    self.tray.set_light_taskbar(light)
                except Exception:
                    pass

    def _save_state(self) -> None:
        # 退出字段必须每次随整体 blob 一起写入：只写一次会被下一次 tick 覆盖（刚退就能复活）
        self.store.save_state(state_blob(
            clock.wall_now(), self.machine.snapshot(),
            self.quit_at, self.quit_reason, self.no_auto_resurrect))

    def _drain_overlay_actions(self) -> None:
        """把全屏层里的真实点击/答案取回来执行（三条退出旁路都只能在这里被放行）。"""
        ov = self.overlay
        if ov is not None and hasattr(ov, "drain_events"):
            for ev in ov.drain_events():
                kind = ev.get("event")
                if kind == "action":
                    self.on_overlay_action(str(ev.get("key", "")))
                elif kind == "answers":
                    self.on_quiz_answers(ev.get("answers") or {})
                elif kind == "quizCancel":
                    # 三问里的叉/Esc：只收起三问，宿主与计时状态都不变
                    self.store.log("quiz_cancel", reason=str(ev.get("reason") or "x"))
                elif kind == "dismiss":
                    # 叉 / Esc：真正关掉弹层；锁定期与打断界面不会因此变成“放行”
                    self.dismiss_overlay(str(ev.get("reason") or "x"))
                elif kind == "devExit":
                    self.dev_exit("button")
                elif kind == "hide":
                    self.store.log("overlay_hidden", mode=self._overlay_kind or "")
                    self.close_overlay(restore_focus=False)
                elif kind == "native_close_blocked":
                    self.store.log("close_blocked", reason="native_window_close", target="overlay")
                if self.overlay is not ov:
                    # 同一批事件里第一个动作已经收起/替换了这个界面（延长、去学习、退出）：
                    # 后面的重复点击（双击）不再执行，否则延长会记两次、退出会重复收尾。
                    self.store.log("overlay_action_dropped", remaining=True)
                    break
        elif ov is not None and hasattr(ov, "drain_actions"):
            for key in ov.drain_actions():
                self.on_overlay_action(key)
        gw = self.gate_window
        if gw is not None and hasattr(gw, "drain_actions"):
            for key in gw.drain_actions():
                self.on_gate_action(key)
        # 宿主异常退出：不要让状态永远卡在“打断中”
        for attr in ("overlay", "gate_window"):
            win = getattr(self, attr)
            if win is None or not hasattr(win, "alive"):
                continue
            if not win.alive:
                if attr == "overlay":
                    self.overlay = None
                    self.store.log("overlay_lost", reason="host_exited")
                    self._notify("打断界面意外关闭", "已自动恢复计时")
                else:
                    self.gate_window = None
                    self.gate_open = False
                    # 拦截失败也不能静默：把“答案没答完就被关掉”记进日志
                    self.store.log("gate_aborted", answered=len(self.gate.answers),
                                   total=len(QUESTIONS), reason="window_destroyed")

    # --------------------------------------------------------------- 打断界面
    def show_interrupt(self) -> None:
        if self.gate_open or self._quitting:
            return
        self.quiz_answers = None
        self._quiz_recorded = False
        self._flush_watch()
        summary = self.store.summary()
        self.store.log("interrupt", session_seconds=round(self.machine.session_watched, 1))
        summary = self.store.summary()  # 打点后重新统计，保证“第 N 次”准确
        # 日汇总视图只读 quiz/*.jsonl：每次打断也写一条轻量记录（不另起存储）
        self.store.record_quiz({
            "record": "interrupt",
            "index": summary.interrupts,
            "today_watched_seconds": round(summary.watched_sec + self._pending_watch, 1),
            "session_seconds": round(self.machine.session_watched, 1),
        })
        spec = self.interrupt_spec(summary)
        self._overlay_title = str(spec.get("title") or "")

        def scene_factory():
            (vw, vh) = art_size_for_screen()
            return build_interrupt_scene(
                (vw, vh),
                session_text=human_duration(self.machine.session_watched),
                today_text=summary.watched_text,
                today_interrupts=summary.interrupts,
                today_extends=summary.extends,
                grace_min=self.cfg.grace_min,
                extend_options=self.cfg.extend_options,
                background=self.cfg.background_image,
            )

        # 记下打断前的前台窗口（比如浏览器全屏视频）：收起后把前台还回去
        from . import winutil

        self._prev_foreground = winutil.foreground_hwnd()
        self._overlay_kind = "interrupt"
        # WebView2 宿主的创建/首帧可能要几秒（冷启动），不能在 Tk 主线程上等：
        # 否则 tick 停摆、状态查询变慢，甚至打断层迟迟不出现。放后台线程，好了再回主线程挂上。
        # tk 兜底后端创建极快，仍然同步走主线程（Tk 控件只能在主线程建）。
        if getattr(self.cfg, "overlay_backend", "web") == "web" and not self.ui_safe:
            self._overlay_building = True
            import threading

            threading.Thread(target=self._build_web_overlay, args=(spec, scene_factory, "interrupt"),
                             daemon=True).start()
        else:
            self.overlay = create_overlay(self.root, scene_factory, self.on_overlay_action, self.cfg, spec,
                                          on_fallback=self._overlay_fallback)
            self._finish_interrupt()

    def _build_web_overlay(self, spec: dict, scene_factory, kind: str = "interrupt") -> None:
        """后台线程：拿预热宿主或冷启动 WebView2，成功后经命令队列回主线程挂接。"""
        ov = None
        try:
            ov = self._take_overlay(spec, scene_factory)
        except Exception:
            ov = None
        self.commands.put({"cmd": "overlay_ready", "overlay": ov, "spec": spec,
                           "scene_factory": scene_factory, "kind": kind})

    def _attach_overlay(self, ov, spec: dict, scene_factory, kind: str = "interrupt") -> None:
        self._overlay_building = False
        # 后台建层期间用户可能已经点了退出/三问（overlay_ready 迟到）：
        # 这时再挂上去会把全屏层压在三问界面上，后面的 tick 又被它挡住。
        reason = ""
        if self._quitting:
            reason = "quitting"
        elif self.gate_open:
            reason = "gate_open"
        elif self.overlay is not None:
            reason = "overlay_exists"
        if reason:
            if ov is not None:
                try:
                    ov.close()
                except Exception:
                    pass
            self.store.log("overlay_discarded", reason=reason)
            return
        if ov is None:
            # 后台没起来（启动失败/超时）：主线程建 tk 兜底，保证一定有一屏
            try:
                ov = create_overlay(self.root, scene_factory, self.on_overlay_action, self.cfg, spec,
                                    on_fallback=self._overlay_fallback)
            except Exception as exc:
                self.store.log("overlay_failed", reason=f"{type(exc).__name__}: {exc}")
                self._notify("打断界面没能打开", "已恢复计时，稍后会再提醒")
                return
        self.overlay = ov
        self._overlay_kind = kind
        if kind == "lock":
            self._finish_lock()
        else:
            self._finish_interrupt()

    def _finish_interrupt(self) -> None:
        self.overlay_count += 1
        self._interrupt_shown_at = time.monotonic()
        backend = "web" if hasattr(self.overlay, "webview2") else "tk"
        self._log_overlay_title(backend)
        self.log.info("打断 #%d：后端=%s", self.overlay_count, backend)
        self._notify("该休息啦～", f"你在 Tabbit 里已经待了 {human_duration(self.machine.session_watched)}")
        self._capture_interrupt_shot()

    def _log_overlay_title(self, backend: str) -> None:
        """运行期证据：标题原样（repr）+ 实际后端，web/tk 各记各的，验收据此判定乱码。"""
        title = str(getattr(self, "_overlay_title", "") or "")
        self.store.log("overlay_title", title=title, path=backend)
        self.log.info("overlay_title=%r path=%s utf8_bytes=%d", title, backend,
                      len(title.encode("utf-8")))

    def _finish_lock(self) -> None:
        """锁定期倒计时页：只记日志（不弹通知、不截“打断”图）。"""
        self._lock_shown_left = int(self.machine.lock_left)
        backend = "web" if hasattr(self.overlay, "webview2") else "tk"
        self._log_overlay_title(backend)
        self.log.info("锁定期页面：剩余 %.0fs，可续 %.0fs", self.machine.lock_left,
                      self.machine.remaining_cycle_allowance())
        self.store.log("lock_layer_shown", lock_left=round(self.machine.lock_left, 1),
                       allowance=round(self.machine.remaining_cycle_allowance(), 1))

    def _finish_lock_period(self) -> None:
        """5 分钟禁看期结束：如果倒计时页还开着，收层并把浏览器还给用户。"""
        self._lock_shown_left = None
        if self.overlay is not None and self._overlay_kind == "lock":
            self.close_overlay(restore_focus=False)
            self._restore_browser("lock_end")
        self.store.log("lock_end", phase=self.machine.phase.value)

    def _overlay_fallback(self, reason: str) -> None:
        """界面降级（WebView2 起不来/页面不认账）→ 事件 + guard.log 都要留原因。"""
        self.store.log("overlay_fallback", reason=reason)
        self.log.warning("overlay_fallback: %s", reason)

    def _capture_interrupt_shot(self) -> None:
        """尽力存一张打断层画面（只截我们自己的窗口），供导出诊断包时取证。

        失败/缺 pywin32 都静默只写日志：截图属于“有更好”，绝不能影响打断本身。
        """
        ov = self.overlay
        if ov is None:
            return
        info = ov.last_info if hasattr(ov, "last_info") else {"hwnd": getattr(ov, "hwnd", 0)}
        hwnd = int((info or {}).get("hwnd") or 0)
        if not hwnd:
            return
        from .diagnostics import capture_window

        dest = self.store.dir / "last-interrupt.png"

        def work() -> None:
            try:
                path, size = capture_window(hwnd, dest)
                self.store.log("interrupt_shot", path=str(path), bytes=size)
            except Exception as exc:
                self.store.log("interrupt_shot_failed", reason=f"{type(exc).__name__}: {exc}")

        timer = threading.Timer(0.6, work)
        timer.daemon = True
        timer.start()

    def _take_overlay(self, spec: dict, scene_factory) -> object | None:
        """后台线程：优先复用预热好的 WebView2 宿主，否则冷启动一个。

        只返回 web 后端（不碰 Tk）；失败返回 None，由主线程建 tk 兜底。
        """
        if self._web_warm is None and self._warm_started:
            # 预热还在拉：等它（最多 20s），别在到点时又重新拉一个宿主——
            # 两个宿主同时冷启动只会更慢，还会把主线程卡更久。
            self._warm_event.wait(timeout=20.0)
        with self._warm_lock:
            warm = self._web_warm
            self._web_warm = None
        if warm is not None and getattr(warm, "alive", False):
            try:
                warm.show(spec)
                return warm
            except Exception:
                try:
                    warm.close()
                except Exception:
                    pass
        return create_web_overlay(
            self.cfg, spec, on_fallback=self._overlay_fallback)

    def _ensure_prewarm(self) -> None:
        """只在打断前 12 秒预热 WebView2：既保证到点立刻显示，又不长期占用 ~100MB。"""
        if self.cfg.overlay_backend != "web" or not webview2_version():
            return
        if self._warm_busy:
            return
        with self._warm_lock:
            if self._web_warm is not None and self._web_warm.alive:
                return
            self._web_warm = None
        self._warm_busy = True
        self._warm_event.clear()
        import threading

        def work():
            try:
                from . import winutil

                # 预热在后台线程里等，不卡界面；给 45s，机器繁忙/首次冷启动也能拉起来
                ov = WebOverlay(None, bounds=winutil.overlay_bounds(self.cfg.overlay_monitor),
                                start_timeout=45.0, on_top=bool(self.cfg.overlay_topmost))
                with self._warm_lock:
                    if self._quitting:
                        ov.close()
                        return
                    self._web_warm = ov
            except Exception as exc:
                print(f"[overlay] 预热失败：{exc}", flush=True)
            finally:
                self._warm_busy = False
                self._warm_event.set()

        threading.Thread(target=work, daemon=True).start()

    def interrupt_spec(self, summary) -> dict:
        """给 HTML 界面下发的首屏状态（不依赖 Pillow，渲染在 WebView2 里）。"""
        return {
            "theme": self.cfg.theme if self.cfg.theme in ("cream", "night", "sticker") else "cream",
            "title": "先停一下下吧～",
            "minutes": int(round(self.cfg.grace_min)),
            "session": max(1, summary.interrupts),
            "stats": {"count": summary.interrupts, "minutes": max(0, int(summary.watched_sec // 60))},
            "extendOptions": [int(x) for x in self.cfg.extend_options],
            "remainingSeconds": None,
            "background": self.cfg.background_image or "",
            "blur": float(self.cfg.background_blur),
            "mode": "interrupt",
            "devExit": bool(getattr(self.cfg, "dev_exit", True)),
            "state": self.machine.state_code(),
        }

    def lock_spec(self) -> dict:
        """锁定期倒计时页：剩余禁看秒数 + 本周期还能续的分钟数（额度用完则空）。"""
        summary = self.store.summary()
        scale = max(1e-9, float(self.cfg.time_scale))
        cap_min = int(self.machine.remaining_cycle_allowance() / (60.0 * scale))
        options = [int(m) for m in self.cfg.extend_options if 1 <= int(m) <= cap_min] if cap_min >= 1 else []
        return {
            "theme": self.cfg.theme if self.cfg.theme in ("cream", "night", "sticker") else "cream",
            "title": "现在还不能看",
            "minutes": 0,
            "session": max(1, summary.interrupts),
            "stats": {"count": summary.interrupts, "minutes": max(0, int(summary.watched_sec // 60))},
            "extendOptions": options,
            "remainingSeconds": round(max(0.0, self.machine.lock_left), 1),
            "background": self.cfg.background_image or "",
            "blur": float(self.cfg.background_blur),
            "mode": "lock",
            "devExit": bool(getattr(self.cfg, "dev_exit", True)),
            "state": self.machine.state_code(),
        }

    def show_lock(self) -> None:
        """用户在锁定期里点开浏览器 → 全屏倒计时页（挡住内容，只能续期或关掉这页）。"""
        if self._quitting or self.gate_open or self.overlay is not None or self._overlay_building:
            return
        if self.machine.phase != Phase.LOCKED:
            return
        spec = self.lock_spec()
        self._overlay_title = str(spec.get("title") or "")
        allowance = self.machine.remaining_cycle_allowance()
        body = ["你刚点了「我去学习」，这 5 分钟内不能再看。",
                "想继续？可以续期，但每个 20 分钟周期最多只能续 5 分钟。"]
        if allowance <= 0.5:
            body = ["这 5 分钟还没结束，而且本周期能续的额度已经用完了。",
                    "点右上角叉或按 Esc 关掉这页，等倒计时结束再回来。"]
        options = spec["extendOptions"]

        def scene_factory():
            (vw, vh) = art_size_for_screen()
            return build_interrupt_scene(
                (vw, vh),
                session_text=human_duration(self.machine.lock_left),
                today_text=self.store.summary().watched_text,
                today_interrupts=self.store.summary().interrupts,
                today_extends=self.store.summary().extends,
                grace_min=self.cfg.grace_min,
                extend_options=options,
                background=self.cfg.background_image,
                headline="现在还不能看",
                body_lines=body,
                foot_line="这页可以关：点叉或按 Esc 关掉，但浏览器仍然是锁着的",
                dev_exit=bool(getattr(self.cfg, "dev_exit", True)),
                mode="lock",
            )

        self._prev_foreground = 0
        self._overlay_kind = "lock"
        self.store.log("lock_layer_request", lock_left=round(self.machine.lock_left, 1),
                       allowance=round(allowance, 1), options=options)
        if getattr(self.cfg, "overlay_backend", "web") == "web":
            self._overlay_building = True
            import threading

            threading.Thread(target=self._build_web_overlay, args=(spec, scene_factory, "lock"),
                             daemon=True).start()
        else:
            self.overlay = create_overlay(self.root, scene_factory, self.on_overlay_action, self.cfg, spec,
                                          on_fallback=self._overlay_fallback)
            self._finish_lock()

    def choose_background(self) -> None:
        """托盘/面板共用：系统文件对话框选图 → 复制进数据目录 → 写配置并立即套用。"""
        from tkinter import filedialog
        import shutil

        path = filedialog.askopenfilename(
            parent=self.root, title="选择打断背景图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.bmp"), ("所有文件", "*.*")])
        if not path:
            return
        dest = Path(self.store.dir) / f"background{Path(path).suffix.lower()}"
        try:
            shutil.copy2(path, dest)
        except Exception as exc:
            self.store.log("background_select_failed", detail=f"{type(exc).__name__}: {exc}")
            self._notify("换背景失败", str(exc)[:120])
            return
        self.cfg.background_image = str(dest)
        save_config(self.cfg, self.store.config_path)
        self.watcher.baseline()
        if self.overlay is not None and hasattr(self.overlay, "update_spec"):
            try:
                self.overlay.update_spec(self.interrupt_spec(self.store.summary()))
            except Exception:
                pass
        self.store.log("background_selected", path=str(dest))
        self._notify("换好背景啦～", f"下次打断就用这张：{dest.name}")

    def on_overlay_action(self, key: str) -> None:
        if key == "extend_grace":
            if self.machine.phase == Phase.LOCKED:
                self.do_renew(self.cfg.grace_min, kind="grace")
            else:
                self.do_extend(self.cfg.grace_min, kind="grace")
        elif key.startswith("extend:"):
            minutes = float(key.split(":", 1)[1])
            if self.machine.phase == Phase.LOCKED:
                self.do_renew(minutes, kind="lock")
            else:
                # 三问答完但结论不够好 → 页面给“再给我 5 分钟”，单独记 kind 便于回看
                persuaded = bool(self.quiz_answers) and not self.quiz_is_good()
                self.do_extend(minutes, kind="persuaded" if persuaded else "custom")
        elif key == "study":
            self.study_flow()
        elif key == "dev_exit":
            self.dev_exit("button")
        elif key == "dismiss":
            self.dismiss_overlay("x")
        elif key == "quit":
            if self._overlay_backend() == "web":
                # HTML 三问：先收答案，再等“真的关掉”的 close
                self.on_quiz_close()
            else:
                self.request_quit("overlay")

    # ------------------------------------------------- 最小化 / 恢复浏览器
    def _browser_hwnd(self) -> int:
        """可用于最小化/恢复的浏览器根窗口：本轮探测结果优先，其次打断前的前台窗口。"""
        from . import winutil

        hw = int(getattr(self._last_status, "window_hwnd", 0) or 0)
        if hw and winutil.window_alive(hw):
            return hw
        prev = int(self._prev_foreground or 0)
        return prev if winutil.window_alive(prev) else hw

    def _minimize_browser(self, reason: str) -> bool:
        from . import winutil

        hw = self._browser_hwnd()
        ok = winutil.minimize_window(hw) if hw else False
        self.store.log("browser_minimize", hwnd=hw, ok=ok, reason=reason)
        return ok

    def _restore_browser(self, reason: str) -> bool:
        from . import winutil

        hw = self._browser_hwnd()
        if not hw:
            self.store.log("browser_restore", hwnd=0, ok=False, reason=reason)
            return False
        restored = winutil.restore_window(hw)
        winutil.force_foreground(hw)
        self.store.log("browser_restore", hwnd=hw, ok=restored, reason=reason)
        return restored

    def study_flow(self, reason: str = "study") -> None:
        """点「我去学习」：浏览器最小化（不关闭）+ 进 5 分钟禁看期。"""
        if self.machine.phase != Phase.INTERRUPT:
            self.store.log("study_ignored", phase=self.machine.phase.value, reason=reason)
            return
        self.machine.resolve_study()
        self.store.log("study", session_seconds=round(self.machine.session_watched, 1),
                       lock_seconds=round(self.machine.lock_left, 1), reason=reason)
        self._minimize_browser(reason)
        # 不把前台还回去：浏览器已经最小化，焦点留在任务栏
        self.close_overlay(restore_focus=False)
        self._flush_watch()
        self._notify("去学习啦", "加油，回来再看会更清醒～")

    def dismiss_overlay(self, reason: str = "x") -> None:
        """叉 / Esc：关掉弹层。锁定期与打断界面都**不会**因此变成“可继续看”。

        - 锁定期：浏览器继续最小化，倒计时照常走；
        - 打断界面：按“我去学习”处理（最小化 + 5 分钟锁定），避免关掉弹窗就绕过。
        """
        state = self.machine.state_code()
        mode = self._overlay_kind or ("lock" if self.machine.phase == Phase.LOCKED else "interrupt")
        self.store.log("dismiss", reason=reason, mode=mode, state=state,
                       phase=self.machine.phase.value)
        if self.machine.phase == Phase.LOCKED:
            self._minimize_browser(f"dismiss_{reason}")
            self.close_overlay(restore_focus=False)
        elif self.machine.phase == Phase.INTERRUPT:
            self.study_flow(reason=f"dismiss_{reason}")
        else:
            self.close_overlay(restore_focus=False)
        self._save_state()

    def dev_exit(self, source: str = "button") -> None:
        """开发者退出：绕过锁定/倒计时，结束守门进程并把浏览器恢复可用。

        受 `cfg.dev_exit` 开关约束（默认开）；关掉后按钮不渲染，这里也直接拒绝执行。
        """
        if not bool(getattr(self.cfg, "dev_exit", True)):
            self.store.log("dev_exit_ignored", source=source, reason="disabled")
            return
        self.store.log("dev_exit", source=source, state=self.machine.state_code(),
                       phase=self.machine.phase.value,
                       lock_left=round(self.machine.lock_left, 1),
                       extend_left=round(self.machine.extra_left, 1))
        t0 = time.monotonic()
        self._restore_browser("dev_exit")
        self.store.log("dev_exit_restore", ms=round((time.monotonic() - t0) * 1000.0, 1))
        self.finish_quit(reason=ExitReason.DEV)

    # --------------------------------------------------------- 三问（HTML 层）
    def quiz_is_good(self) -> bool:
        a = self.quiz_answers or {}
        return quiz_good(bool(a.get("q1")), bool(a.get("q2")), bool(a.get("q3")))

    def on_quiz_answers(self, data: dict) -> None:
        """页面回传的完整三问答案：立刻落盘（强杀也不会静默丢）。"""
        a = {
            "q1": bool(data.get("q1")),
            "q2": bool(data.get("q2")),
            "q3": bool(data.get("q3")),
            "ts": data.get("ts") or "",
            "tsMs": int(data.get("tsMs") or 0),
        }
        self.quiz_answers = a
        if not self._quiz_recorded:
            self._quiz_recorded = True
            self._record_quiz("web")

    def on_quiz_close(self) -> None:
        if not self.quiz_answers:
            # 旁路/异常路径：没有答案就不许退出，并留证据
            self.store.log("close_blocked", reason="answers_missing", source="guard_close")
            self._notify("还要回答三个问题", "点“关闭程序”完成三问后才能退出～")
            return
        self.finish_quit()

    def _record_quiz(self, source: str) -> None:
        a = self.quiz_answers or {}
        summary = self.store.summary()
        rec = {
            "date": local_date(),
            "record": "quiz",
            "q1": a.get("q1"), "q2": a.get("q2"), "q3": a.get("q3"),
            "verdict": "good" if self.quiz_is_good() else "soft",
            "source": source,
            "watched_seconds": round(self.machine.session_watched + self._pending_watch, 1),
            "today_watched_seconds": round(summary.watched_sec + self._pending_watch, 1),
            "today_interrupt_index": max(1, summary.interrupts),
            "ts_client": a.get("ts") or "",
            "tsMs_client": a.get("tsMs") or 0,
        }
        self.store.record_quiz(rec)
        # 事件日志里也各留一条，日汇总/历史查询都靠它
        for q in QUESTIONS:
            raw = a.get(q.id)
            val = "yes" if raw else "no"
            self.store.log("answer", question_id=q.id, question=q.text, answer=val,
                           answer_label=ANSWER_LABELS[val], source=source,
                           verdict=rec["verdict"], today_interrupt_index=rec["today_interrupt_index"])

    def debug_interrupt(self) -> None:
        """托盘/调试用：立刻打断一次。"""
        # 退出中 / 锁屏休眠中不再拉起全屏层（同批命令里 shutdown、suspend 可能先到）
        if self._quitting or self.suspended:
            return
        if self.overlay is None and not self.gate_open and not self._overlay_building:
            now = time.monotonic()
            # set_presence 与 interrupt 可能在同一批命令里到达：先把会话建立起来，
            # 否则下一 tick 会把刚设成 INTERRUPT 的 phase 当成新会话重置回 COUNTING
            if not self.machine.session_active:
                self.machine.tick(now, True)
            self.machine.fire_interrupt(now)
            self.show_interrupt()

    def close_overlay(self, wait: bool = False, restore_focus: bool = True) -> None:
        """收起全屏层并销毁 WebView2 宿主（按需创建/销毁，空闲时不常驻）。"""
        ov = self.overlay
        if ov is None:
            return
        self.overlay = None
        self._overlay_kind = ""
        try:
            ov.close()
            if wait and hasattr(ov, "wait_exit"):
                ov.wait_exit(1.5)
        except Exception:
            pass
        prev = self._prev_foreground if restore_focus and not self._quitting else 0
        self._prev_foreground = 0
        if prev:
            # 等宿主窗口真正销毁后，再把前台还给原来的窗口（任务栏/Alt+Tab 状态也一致）
            self.root.after(350, lambda: self._restore_foreground(prev))

    def _restore_foreground(self, hwnd: int) -> None:
        from . import winutil

        alive = winutil.window_alive(hwnd)
        if alive and not self._quitting:
            winutil.force_foreground(hwnd)
        self.store.log("focus_restore", prev=int(hwnd), alive=alive,
                       fg=winutil.foreground_hwnd())

    def _close_warm(self, wait: bool = False) -> None:
        with self._warm_lock:
            ov = self._web_warm
            self._web_warm = None
        if ov is not None:
            try:
                ov.close()
                if wait and hasattr(ov, "wait_exit"):
                    ov.wait_exit(1.5)
            except Exception:
                pass

    def do_extend(self, minutes: float, kind: str = "custom") -> None:
        sec = self.machine.resolve_extend(minutes, scale=self.cfg.time_scale)
        if sec <= 0:
            # 本周期 5 分钟额度已用完：不关层、不记录“已延长”，只留拒绝原因
            self.store.log("extend_denied", minutes=round(minutes, 1), kind=kind,
                           cycle_used=round(self.machine.cycle_used, 1))
            return
        self.store.log("extend", minutes=round(minutes, 1), kind=kind, granted_seconds=round(sec, 1),
                       cycle_used=round(self.machine.cycle_used, 1), at=clock.wall_now())
        day = self.store.summary()
        # 延长记录同样写进 quiz/*.jsonl，托盘日汇总只读这一处
        self.store.record_quiz({
            "record": "extend",
            "minutes": round(minutes, 1),
            "extend_kind": kind,
            "granted_seconds": round(sec, 1),
            "cycle_used_seconds": round(self.machine.cycle_used, 1),
            "today_watched_seconds": round(day.watched_sec + self._pending_watch, 1),
        })
        self.close_overlay()
        self._notify(f"再看 {int(minutes)} 分钟", "到点我会再来叫你～")
        self._save_state()

    def do_renew(self, minutes: float, kind: str = "lock") -> None:
        """锁定期续期：每次落记录（时间 / 续多久 / 本周期累计用掉多少），额度用完就没第二次。"""
        if self.machine.phase != Phase.LOCKED:
            self.store.log("renew_ignored", phase=self.machine.phase.value, kind=kind)
            return
        grant = self.machine.renew_from_lock(minutes, scale=self.cfg.time_scale)
        if grant <= 0:
            self.store.log("renew_denied", minutes=round(minutes, 1), kind=kind,
                           cycle_used=round(self.machine.cycle_used, 1))
            # 留在锁定期页上，把可选按钮刷新成“无可续额度”
            if self.overlay is not None and hasattr(self.overlay, "update_spec"):
                try:
                    self.overlay.update_spec(self.lock_spec())
                except Exception:
                    pass
            return
        self.store.log("renew", minutes=round(minutes, 1), kind=kind, granted_seconds=round(grant, 1),
                       cycle_used=round(self.machine.cycle_used, 1), renewals=self.machine.renewals,
                       at=clock.wall_now())
        day = self.store.summary()
        self.store.record_quiz({
            "record": "renew",
            "minutes": round(minutes, 1),
            "renew_kind": kind,
            "granted_seconds": round(grant, 1),
            "cycle_used_seconds": round(self.machine.cycle_used, 1),
            "today_watched_seconds": round(day.watched_sec + self._pending_watch, 1),
        })
        self.close_overlay()
        self._save_state()

    # ----------------------------------------------------------------- 退出三问
    def request_quit(self, source: str = "unknown") -> None:
        if self._quitting:
            return
        if self.gate_open:
            return
        self._quit_source = str(source or "unknown")
        self._gate_return_to_overlay = self.overlay is not None
        self.close_overlay(restore_focus=False)  # 三问界面马上接管前台
        self.gate.reset()
        self.gate_open = True
        self.store.log("quit_request", source=source)
        self._render_gate()

    def _render_gate(self) -> None:
        ok = self.gate.is_complete
        scene = build_quit_scene(
            art_size_for_screen(),
            questions=[(q.id, q.text) for q in QUESTIONS],
            answers=dict(self.gate.answers),
            enabled_keys={f"answer:{q.id}:{v}" for q in QUESTIONS for v in ("yes", "no")} | ({"confirm_quit"} if ok else set()),
            background=self.cfg.background_image,
        )
        if self.gate_window is None:
            self.gate_window = FullscreenOverlay(self.root, scene, self.on_gate_action)
        else:
            self.gate_window.update_scene(scene)
            try:
                self.gate_window.win.focus_force()
            except Exception:
                pass

    def on_gate_action(self, key: str) -> None:
        if key.startswith("answer:"):
            _, qid, val = key.split(":")
            self.gate.answer(qid, val)
            self._render_gate()
        elif key == "confirm_quit":
            allowed, why = self.gate.can_quit()
            if not allowed:
                self._notify("还不能退出", why)
                return
            self.quiz_answers = {
                q.id: (self.gate.answers.get(q.id) == "yes") for q in QUESTIONS
            }
            self.quiz_answers["ts"] = ""
            self.quiz_answers["tsMs"] = 0
            if not self._quiz_recorded:
                self._quiz_recorded = True
                self._record_quiz("tk")
            self.finish_quit()
        elif key == "cancel_quit":
            self.close_gate()
            if self._gate_return_to_overlay:
                self.show_interrupt()

    def close_gate(self) -> None:
        if self.gate_window is not None:
            self.gate_window.close()
            self.gate_window = None
        self.gate_open = False

    def finish_quit(self, reason: ExitReason | None = None) -> None:
        """三问答完/开发者退出才走到这里：落盘 + 结算 -> 真正退出。

        **必须“点了就有反应”**：所有窗口同步收掉只花几十毫秒，可能阻塞的收尾
        （托盘、控制通道、预热宿主）挪到后台线程；2.5 秒兜底强杀。
        旧实现把 close_overlay(wait=True) / _close_warm(wait=True) / tray.stop() 全放在
        Tk 主线程上，宿主退出慢时界面直接假死（用户看到的就是“卡很久才退出”）。
        """
        if self._quitting:
            return
        t0 = time.monotonic()
        print("[quit] 开始退出收尾", file=sys.stderr, flush=True)
        if reason is None:
            reason = classify_quiz_exit(self._quit_source, self.machine.state_code())
        blob = quit_blob(reason, clock.wall_now())
        self.quit_at = float(blob["quit_at"])
        self.quit_reason = str(blob["quit_reason"])
        self.no_auto_resurrect = bool(blob["no_auto_resurrect"])
        self.store.log("quit_reason", reason=self.quit_reason, quit_at=self.quit_at,
                       no_auto_resurrect=self.no_auto_resurrect,
                       source=self._quit_source or "unknown")
        if not self._quiz_recorded:
            for rec in self.gate.records():
                self.store.log("answer", **rec)
        self._flush_watch()
        summary = self.store.summary()
        self.store.log("quit", today_watched=round(summary.watched_sec, 1), interrupts=summary.interrupts, extends=summary.extends,
                       reason=self.quit_reason, quit_at=self.quit_at)
        # 只做统计说明，不作为退出条件：触发口径是 60 分钟滑动窗口（>1200s）
        self.log.info("退出：滑动窗口内观看 %.0fs（仅统计，不作为退出条件），本次会话 %.0fs，"
                      "打断 %d 次，延长 %d 次，原因=%s",
                      self.machine.window_watched(), self.machine.session_watched,
                      summary.interrupts, summary.extends, self.quit_reason)
        self._save_state()
        self._quitting = True
        # 1) 同步：把能看见的窗口立刻收掉（close() 只发命令，不等子进程）
        self.close_gate()
        self.close_overlay(wait=False, restore_focus=False)
        self._close_warm(wait=False)
        self.store.log("quit_teardown", stage="windows_closed",
                       elapsed=round(time.monotonic() - t0, 3))
        print(f"[quit] 窗口已收（{round(time.monotonic() - t0, 3)}s）", file=sys.stderr, flush=True)
        # 2) 兜底：数据已落盘，之后任何一步卡住都强行在 2.5 秒内结束进程
        self._hard_exit_guard(2.5)
        # 3) 异步：托盘/电源监听/控制通道这些可能阻塞的收尾
        threading.Thread(target=self._teardown_worker, args=(t0,), daemon=True).start()

    def _teardown_worker(self, t0: float) -> None:
        for name, fn in (("tray", lambda: self.tray.stop() if self.tray is not None else None),
                         ("power", self._stop_power),
                         ("server", lambda: self.server.stop() if self.server is not None else None)):
            try:
                fn()
            except Exception as exc:
                self.store.log("quit_teardown_error", step=name,
                               error=f"{type(exc).__name__}: {exc}")
            self.store.log("quit_teardown", stage=name, elapsed=round(time.monotonic() - t0, 3))
        try:
            self.commands.put({"cmd": "tk_destroy"})
        except Exception:
            pass

    def _poll_quit(self) -> None:
        """退出态下主线程只处理“销毁窗口”，其余命令一律丢弃（不再建界面）。"""
        while True:
            try:
                item = self.commands.get_nowait()
            except Exception:
                return
            if isinstance(item, dict) and item.get("cmd") == "tk_destroy":
                try:
                    self.root.destroy()
                except tk.TclError:
                    pass
                return

    def _hard_exit_guard(self, delay: float = 5.0) -> None:
        def bang() -> None:
            try:
                sys.stderr.flush()
                sys.stdout.flush()
            except Exception:
                pass
            os._exit(0)

        timer = threading.Timer(delay, bang)
        timer.daemon = True
        timer.start()

    # ------------------------------------------------------------------- 面板
    def open_panel(self) -> None:
        if self.panel is None:
            from .ui.panel import Panel
            self.panel = Panel(self.root, self)

        self.panel.show()
        self.panel.refresh()

    def open_summary(self) -> None:
        """托盘菜单「今日汇总」：只读 quiz/*.jsonl 的当日账本。"""
        try:
            if self.day_window is None:
                from .ui.daywindow import DayWindow
                self.day_window = DayWindow(self.root, self.store)
            self.day_window.show()
            print("[summary] 今日汇总已打开", flush=True)
        except Exception:
            traceback.print_exc()

    def export_diagnostics(self, out_dir=None, days: int = 7) -> dict:
        """托盘/面板入口：选目录（默认桌面）→ 生成诊断 zip。

        全程只读写本地文件，不联网、不上传；任何一项读不到都写进 README，不整体失败。
        """
        from .diagnostics import build_diagnostic_zip, desktop_dir

        target = Path(out_dir) if out_dir else None
        if target is None:
            from tkinter import filedialog

            picked = filedialog.askdirectory(
                parent=self.root, title="选择诊断包保存位置（默认桌面）",
                initialdir=str(desktop_dir()), mustexist=True)
            if not picked:
                self.diagnostics_note = "已取消导出"
                self.store.log("diagnostics_export", ok=False, reason="cancelled")
                if self.on_state_change:
                    self.on_state_change()
                return {"ok": False, "reason": "cancelled"}
            target = Path(picked)
        try:
            res = build_diagnostic_zip(store=self.store, cfg=self.cfg, out_dir=target, days=days)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self.last_export = None
            self.diagnostics_note = f"导出失败：{detail}"
            self.store.log("diagnostics_export", ok=False, reason=detail)
            self.log.error("diagnostics_export 失败：%s", detail)
            self._notify("诊断包导出失败", detail[:160])
            if self.tray is None:
                try:
                    from tkinter import messagebox

                    messagebox.showerror("诊断包导出失败", detail, parent=self.root)
                except Exception:
                    pass
            if self.on_state_change:
                self.on_state_change()
            return {"ok": False, "error": detail}

        self.last_export = res
        self.diagnostics_note = f"诊断包已保存：{res['path']}"
        if res.get("missing"):
            self.diagnostics_note += f"（{len(res['missing'])} 项缺失，已在 README 注明）"
        self.store.log("diagnostics_export", ok=True, path=res["path"], bytes=res["bytes"],
                       items=len(res["items"]), missing=res.get("missing", []),
                       sanitized_removed=res.get("sanitized_removed", []), days=res.get("days"))
        self.log.info("diagnostics_export ok：%s（%d 字节，缺失 %d 项，剔除 %s）",
                      res["path"], res["bytes"], len(res.get("missing", [])),
                      res.get("sanitized_removed") or "无")
        self._notify("诊断包已导出", res["path"])
        if self.tray is None:
            try:
                from tkinter import messagebox

                messagebox.showinfo("诊断包已导出", f"文件位置：{res['path']}", parent=self.root)
            except Exception:
                pass
        if self.on_state_change:
            self.on_state_change()
        return res

    def apply_config(self, cfg: Config) -> None:
        self.cfg = cfg.normalized()
        save_config(self.cfg, self.store.config_path)
        self.watcher.baseline()  # 自己写的，不触发热更新
        if hasattr(self.source, "cfg"):
            self.source.cfg = self.cfg
        elif hasattr(self.source, "_cfg"):
            self.source._cfg = self.cfg
        self.machine.cfg = MachineConfig.from_config(self.cfg)

    # ------------------------------------------------------------------- 其它
    def _notify(self, title: str, message: str) -> None:
        if self.tray is not None:
            try:
                self.tray.notify(title, message)
            except Exception:
                pass

    def mem_report(self) -> dict:
        """测试/诊断用：Python 对象数量 + tracemalloc 前 12 个分配点（不改变功能）。"""
        import gc
        import tracemalloc

        info: dict = {"gc_objects": len(gc.get_objects())}
        if tracemalloc.is_tracing():
            snap = tracemalloc.take_snapshot()
            stats = snap.statistics("lineno")
            info["total_kb"] = round(sum(s.size for s in stats) / 1024, 1)
            info["top"] = [
                {"site": f"{s.traceback[0].filename.rsplit(chr(92), 1)[-1]}:{s.traceback[0].lineno}",
                 "kb": round(s.size / 1024, 1), "count": s.count}
                for s in stats[:12]
            ]
        return {"ok": True, "mem": info}

    def status(self) -> dict:
        now = time.monotonic()
        s = self.store.summary()
        p = self._last_status
        return {
            "app": {"running": not self._quitting, "paused": self.paused, "overlay": self.overlay is not None,
                    "overlay_count": self.overlay_count, "gate": self.gate_open, "tick_age_ms": int((now - self._last_tick) * 1000),
                    "overlay_window": self._overlay_info(), "backend": self._overlay_backend(),
                    "quiz_answers": dict(self.quiz_answers) if self.quiz_answers else None,
                    "overlay_pid": getattr(self.overlay or self.gate_window, "host_pid", None),
                    "selfcheck": self.selfcheck,
                    "tray": bool(self.tray is not None and getattr(self.tray, "alive", True)),
                    "diagnostics": {"last_export": self.last_export, "note": self.diagnostics_note}},
            "system": {"suspended": self.suspended, "reason": self.suspend_reason,
                       "listener": bool(self.power_listener and self.power_listener.alive()),
                       "simulated_pause": self.paused},
            "presence": {"detected": p.detected, "counts": p.counts, "running": p.running, "windows": p.window_count,
                         "minimized": p.all_minimized, "pids": list(p.pids), "title": p.title, "reason": p.reason,
                         "foreground": p.foreground, "idle_sec": round(p.idle_sec, 1), "active": p.active,
                         "window_hwnd": p.window_hwnd, "debounced_counts": self._count_ready},
            "machine": {"phase": self.machine.phase.value, "state": self.machine.state_code(),
                        "session_seconds": round(self.machine.session_watched, 1),
                        "since_break": round(self.machine.watched, 1),
                        "window_watched": round(self.machine.window_watched(), 1),
                        "window_seconds": round(self.machine.cfg.window_sec, 1),
                        "extra_left": round(self.machine.extra_left, 1),
                        "lock_left": round(self.machine.lock_left, 1),
                        "cycle_used": round(self.machine.cycle_used, 1),
                        "cycle_cap": round(self.machine.cfg.cycle_cap_sec, 1),
                        "renewals": self.machine.renewals,
                        "overlay_kind": self._overlay_kind,
                        "next_interrupt_in": None if self.machine.next_interrupt_in() is None else round(self.machine.next_interrupt_in(), 1)},
            "today": s.to_dict(),
            "config": {"interval_min": self.cfg.interval_min, "grace_min": self.cfg.grace_min,
                       "count_when_minimized": self.cfg.count_when_minimized, "time_scale": self.cfg.time_scale,
                       "window_min": self.cfg.window_min, "lock_min": self.cfg.lock_min,
                       "cycle_extend_min": self.cfg.cycle_extend_min, "idle_max_sec": self.cfg.idle_max_sec,
                       "media_exempt": self.cfg.media_exempt,
                       "focus_debounce_sec": self.cfg.focus_debounce_sec, "dev_exit": self.cfg.dev_exit,
                       "interval_seconds": round(self.cfg.interval_sec, 1),
                       "background": self.cfg.background_image},
            "gate": {"answered": dict(self.gate.answers), "complete": self.gate.is_complete},
            "auth": self.procwatch.status(now),
            "clock": {"last_jump": self.clock_jump,
                      "mono_seconds": round(now, 1)},
        }

    def _overlay_info(self) -> dict | None:
        ov = self.overlay or self.gate_window
        if ov is None:
            return None
        if hasattr(ov, "last_info"):
            return ov.last_info
        return {"hwnd": getattr(ov, "hwnd", 0), "bounds": list(getattr(ov, "bounds", ()))}

    def _overlay_backend(self) -> str | None:
        ov = self.overlay or self.gate_window
        if ov is None:
            return None
        return "web" if hasattr(ov, "host_pid") else "tk"

    def _stop_power(self) -> None:
        if self.power_listener is not None:
            try:
                self.power_listener.stop()
            except Exception:
                pass
            self.power_listener = None

    def shutdown(self, force: bool = False) -> None:
        """force=True 仅用于验收/调试，正常退出必须走三个问题。"""
        if self._quitting:
            return
        if not force:
            self.request_quit("shutdown")
            return
        self._quitting = True
        self.close_gate()
        self.close_overlay(wait=True)
        self._close_warm(wait=True)
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        self._stop_power()
        if self.server is not None:
            self.server.stop()
        self._hard_exit_guard(4.0)
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def art_size_for_screen() -> tuple[int, int]:
    from . import winutil
    _, _, w, h = winutil.virtual_screen()
    return w, h
