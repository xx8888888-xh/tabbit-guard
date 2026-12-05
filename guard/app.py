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
from . import notify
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
# 周期快照：每 10 秒落一条完整现场（计时/检测/界面/压制/延迟），
# 排查“为什么没打断/为什么最小化/时间对不对”时不用再靠零散事件拼现场。
SNAPSHOT_EVERY = 10.0
# presence 变化日志的节流：Alt-Tab 抖动时同一秒内不重复刷。
PRESENCE_LOG_GAP = 1.0
# 同一异常 30 秒内只落一条（带 repeats），避免持续异常把日志刷爆。
ERROR_LOG_GAP = 30.0
# 同一 IPC 命令 0.5 秒内只记一条（托盘双击/旧页面重复请求）。
IPC_LOG_GAP = 0.5
# 锁定期重复弹出倒计时页的最小间隔：刚关掉这页就立刻再盖上来，会像“抢窗口”。
# 只影响自动重弹；托盘里的恢复入口不受限制（那是用户主动要看）。
LOCK_REENTRY_GAP = 5.0
# 打断页摆出来这么久还没做选择（学习/再看一会儿），就自动开始强制休息。
# 否则用户停在打断页上不动，10 分钟永远不会开始——看起来就像“限制没解除”。
INTERRUPT_AUTO_STUDY_SEC = 20.0
# 锁定页被关掉/宿主退出后的兜底刷新间隔：休息期必须有可见倒计时，不能“黑箱禁看”
LOCK_REFRESH_GAP = 20.0
# 提醒/锁定期间的浏览器压制：只在这一小段启用 200ms 小间隔扫描（tick 的 500ms 太慢，
# 用户点回浏览器后能空出可浏览的窗口）；非提醒时段完全不跑。
SUPPRESS_SCAN_MS = 200
# 压制动作的日志节流：同一窗口 2 秒内只记一条，避免“连续最小化”刷出事件风暴。
SUPPRESS_EVENT_GAP = 2.0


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
        self._lock_reentry_at = 0.0     # 上一次自动重弹倒计时页的时刻（节流用）
        self._lock_reentry_count = 0    # 本次禁看期自动重弹次数（写进日志，便于回看是否“抢窗口”）
        # 被全屏压住的那条提醒：退出全屏/解锁后补发一条可读 Toast（None = 没有欠账）
        self._remind_pending: dict | None = None
        self._fs_probe_at = 0.0         # 上一次查询 SHQueryUserNotificationState 的时刻（节流）
        self._minimize_at = 0.0         # 上一次最小化浏览器的时刻（避免同一秒反复 minimize）
        # 提醒期间的“按住浏览器”：phase=interrupt/locked 时 200ms 扫一遍，见还原就压回去
        self._suppress_on = False
        self._suppress_job = None
        self._suppress_at = 0.0
        self._suppress_count = 0
        # 休息结束后“这次看多久”的选择窗（同一时刻只允许一个；取消后 2.5s 内不重复弹）
        self._pick_win = None
        self._pick_next_at = 0.0
        # 每次启动自动询问时长的时刻（>0 表示这次启动还没问过；入口已选好时长为 0）
        self._pick_boot_at = 0.0
        # 托盘/面板打开的设置窗（同一时刻只允许一个）
        self._settings_win = None
        # 右边缘状态窗：可随时启用/停用；visible 只由 Tk 主线程改，托盘勾选读 armed
        self.status_window = None
        self.status_window_visible = False
        self.status_window_armed = bool(getattr(cfg, "status_window", True))
        self._suppress_try_at: dict[int, float] = {}
        self._suppress_log_at: dict[int, float] = {}
        # 这一轮被最小化过的浏览器窗口：禁看期结束时按这个名单还原。
        # 不能只靠“当前检测到的可见窗口”——窗口被压进任务栏后检测器会给 0，
        # 于是 10 分钟结束后窗口一直扣在任务栏（用户看到的“不还原”）。
        self._suppressed_hwnds: list[int] = []
        # pid → 是否浏览器（按 exe 名兜底判定，压制期内缓存，启停时清空）
        self._suppress_pid_named: dict[int, bool] = {}
        self._web_warm: object | None = None
        self._warm_lock = threading.Lock()
        self._warm_started = False
        self._warm_busy = False
        self._warm_event = threading.Event()
        self._warm_failed_at = 0.0       # 上次预热失败时刻：失败后退避，避免每 tick 重拉宿主
        self._warm_cancel = False        # 冷启动已接管：迟到的预热宿主必须立即关闭
        # 最近一次从 config.json 读到的 interval_min（未经入口选时长改写）。
        # 热更新/设置保存时用它判断“用户真的改了间隔”，避免任意设置变更把本轮预算重置。
        self._config_interval_min = float(getattr(cfg, "interval_min", 30.0))
        self.gate_window: object | None = None
        self.gate_open = False
        self.quiz_answers: dict | None = None
        self._quiz_recorded = False
        self._gate_return_to_overlay = False
        self._gate_return_kind = ""
        self._pending_watch = 0.0
        self._last_flush = time.monotonic()
        self._last_tick = time.monotonic()
        self._started_at = time.monotonic()
        # 密集日志的内部状态（只影响写日志，不参与任何判定）
        self._last_snapshot = 0.0
        self._last_presence_key: tuple | None = None
        self._last_presence_state: dict | None = None
        self._last_presence_at = 0.0
        self._presence_pending_key: tuple | None = None
        self._err_state: tuple[str, float, int] = ("", 0.0, 0)
        self._ipc_log_at: dict[str, float] = {}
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
        self._quit_source = ""
        self.commands: "queue.Queue[dict]" = queue.Queue()
        self.tray = None
        self.panel = None
        self.last_export: dict | None = None
        self.diagnostics_note = ""
        self.log = logging.getLogger("tabbit.guard")
        self.server: ControlServer | None = None
        self._job = None
        self._pump_job = None
        self.on_state_change: Callable[[], None] | None = None
        self._restore()

    # ------------------------------------------------------------- 生命周期
    def _restore(self) -> None:
        snap = self.store.load_state()
        if snap:
            # state_blob 把会话字段放在 machine 子对象里；顶层 session_active 只是
            # 兼容旧格式。以前只读顶层导致“恢复”永远不生效，重启即清空本轮额度/锁定。
            machine_snap = snap.get("machine") if isinstance(snap.get("machine"), dict) else {}
            try:
                saved = float(snap.get("saved_epoch", 0) or 0)
            except (TypeError, ValueError):
                saved = 0.0
            gap = clock.wall_now() - saved
            try:
                live_lock = float(machine_snap.get("lock_left", 0) or 0)
            except (TypeError, ValueError):
                live_lock = 0.0
            session_active = bool(machine_snap.get("session_active", snap.get("session_active")))
            phase_name = str(machine_snap.get("phase") or "")
            # 锁定期/延长即使 session_active 丢失也必须恢复：这是硬约束，不能靠重启解锁。
            must_restore = (session_active or live_lock > 0.0
                            or phase_name in (Phase.LOCKED.value, Phase.EXTEND.value))
            restored = False
            # 0 <= gap <= 容忍窗口：时钟回拨造成的负 gap、未来时间戳的陈旧快照都不恢复。
            if must_restore and 0.0 <= gap <= max(5, self.cfg.absent_end_sec):
                self.machine.restore(machine_snap)
                # watch_log 存的是上一个进程的 monotonic 坐标，跨进程不可复用；
                # 它只是诊断账本，清掉不影响本轮预算与打断（真实计数用 watched）。
                self.machine.watch_log = []
                restored = True
                # 避免把“上次已打断但没选择”的界面恢复出来
                if self.machine.phase == Phase.INTERRUPT:
                    self.machine.phase = (Phase.COUNTING if self.machine.session_active
                                          else Phase.AWAIT_PICK)
            if self.machine.phase == Phase.IDLE:
                # 本次启动还没选过时长：先压着，浏览器一动就问“这次看多久”
                self.machine.phase = Phase.AWAIT_PICK
            try:
                self.store.log("state_restore", gap_seconds=round(gap, 1), restored=restored,
                               phase=self.machine.phase.value,
                               session_active=bool(self.machine.session_active),
                               session_seconds=round(self.machine.session_watched, 1),
                               since_break=round(self.machine.watched, 1),
                               window_watched=round(self.machine.window_watched(), 1))
            except Exception:
                pass
        elif self.machine.phase == Phase.IDLE:
            # 本次启动还没选过时长：先压着，浏览器一动就问“这次看多久”
            self.machine.phase = Phase.AWAIT_PICK

    def start(self, with_panel: bool = True, *, keep_cooldown: bool = False) -> None:
        self.server = ControlServer(self._handle_command, self.store.dir)
        if self.server.start_server() is None:
            self.store.log("control_server_failed", reason="no_free_port")
        self.procwatch.prime(time.monotonic())
        self.log.info("启动：数据目录=%s 后端=%s 自检=%s 冻结=%s",
                      self.store.dir, self.cfg.overlay_backend,
                      (self.selfcheck or {}).get("summary", "未运行"), getattr(sys, "frozen", False))
        cfg = self.cfg
        self.store.log("app_start", frozen=bool(getattr(sys, "frozen", False)),
                       panel=bool(with_panel), pid=os.getpid(),
                       data_dir=str(self.store.dir), backend=cfg.overlay_backend,
                       ui_safe=bool(self.ui_safe),
                       selfcheck_ok=(self.selfcheck or {}).get("ok"),
                       selfcheck_summary=(self.selfcheck or {}).get("summary", ""),
                       interval_min=cfg.interval_min, window_min=cfg.window_min,
                       lock_min=cfg.lock_min, mini_rest_sec=cfg.mini_rest_sec,
                       cycle_extend_min=cfg.cycle_extend_min,
                       idle_max_sec=cfg.idle_max_sec,
                       count_when_unfocused=bool(cfg.count_when_unfocused),
                       count_when_minimized=bool(cfg.count_when_minimized),
                       focus_debounce_sec=cfg.focus_debounce_sec,
                       time_scale=cfg.time_scale, media_exempt=bool(cfg.media_exempt),
                       status_window=bool(getattr(cfg, "status_window", True)))
        if self.ui_safe:
            code = self.selfcheck.get("code") or "SC_UNKNOWN"
            self.store.log("ui_safe_only", code=code, summary=self.selfcheck.get("summary", ""))
            self.log.warning("渲染自检未通过（%s）：主题界面已禁用，改用最小安全界面", code)
            self._notify("界面已降级",
                         f"渲染自检没通过（{code}），这次只能用系统字体的安全界面，不显示主题界面。")
        # 守门员真的起来了（手动启动或冷却到期后的拉起）：清掉上次退出标记。
        # 不清的话 state.json 里旧的 quit_at 会继续拦住下一次入口。
        # 例外：入口在冷却期里特意把守门员拉回来（--keep-cooldown），冷却是用户看得见的状态，
        # 必须保留，否则“再点一次浏览器”就等于绕过冷却。
        self._sync_quit_marker(keep=keep_cooldown)
        self._save_state()
        if self.machine.phase == Phase.AWAIT_PICK:
            # 规则 1：每次启动都自动询问“这次看多久”。留 4 秒宽限，让入口那边
            # 已经选好的时长（set_watch_limit）先到达，避免同一轮弹两个选择窗。
            self._pick_boot_at = time.monotonic() + 4.0
        if bool(getattr(self.cfg, "status_window", True)):
            # 右边缘状态窗：启动时只“启用”，不显示；鼠标碰到屏幕右边缘才滑出
            self.root.after(300, self.arm_status_window)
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
        self._log_ipc(name, cmd or {})
        if name == "status":
            return self.status()
        if name == "auth_unlock":
            # 入口进程选好时长后告诉守门员“这次启动已授权”；只传路径 + 有效期，不传密码
            info = self.procwatch.grant(str(cmd.get("exe") or ""), time.monotonic(),
                                        float(cmd.get("ttl") or 120.0))
            self.store.log("auth_unlock", exe=info["exe"], ttl=info["ttl"])
            return {"ok": True, **info}
        if name == "set_watch_limit":            # 入口选了观看时长（30 分钟 / 1 小时 / 自定义）→ 本轮预算，从 0 重新累计
            try:
                secs = self.machine.set_watch_limit(float(cmd.get("minutes") or 0.0) * 60.0,
                                                    scale=self.cfg.time_scale)
            except (TypeError, ValueError) as exc:
                # 强制休息/打断页/延长中重新选时长会绕过剩余约束：拒绝并留痕。
                self.store.log("watch_limit_refused", phase=self.machine.phase.value,
                               minutes=cmd.get("minutes"), reason=str(exc))
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            # 面板/托盘文案读的是 cfg，这里同步一份，避免显示“30 分钟”却按 60 分钟计时
            self.cfg.interval_min = secs / 60.0
            self.cfg.window_min = max(float(self.cfg.window_min), secs / 60.0)
            self._pick_boot_at = 0.0      # 入口已经问过时长了：启动时不再重复弹选择窗
            self.store.log("watch_limit", seconds=round(secs, 1),
                           minutes=round(secs / 60.0, 1), source="gate")
            self._sync_tray_title(None)
            return {"ok": True, "seconds": secs}
        if name == "reload_config":
            # 设置窗保存后叫醒守门员，让新配置立刻生效（不用重启程序）
            try:
                from .config import load_config as _load_cfg

                cfg = _load_cfg(self.store.config_path)
                self.apply_config(cfg)
                return {"ok": True, "interval_min": cfg.interval_min,
                        "lock_min": cfg.lock_min, "mini_rest_sec": cfg.mini_rest_sec}
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if name == "status_window":
            # 只入队：窗口必须在 Tk 主线程创建/显隐（控制通道在线程池里跑）
            self.commands.put({"cmd": "status_window_show" if cmd.get("show", True)
                               else "status_window_hide"})
            return {"ok": True, "visible": bool(cmd.get("show", True))}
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
                elif name == "settings":
                    self.open_settings()
                elif name == "toggle_status_window":
                    self.toggle_status_window()
                elif name == "status_window_show":
                    self.show_status_window()
                elif name == "status_window_hide":
                    self.hide_status_window()
                elif name == "export_diagnostics":
                    self.export_diagnostics(cmd.get("dir"), days=int(cmd.get("days") or 7))
                elif name == "interrupt":
                    self.debug_interrupt()
                elif name == "show_overlay":
                    self.show_current_overlay()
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
                        # 验收用：把假窗口挂到受控的真实 HWND（不碰真实浏览器窗口）
                        if "hwnd" in cmd and hasattr(self.source, "window_hwnd"):
                            self.source.window_hwnd = int(cmd.get("hwnd") or 0)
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
                self._log_error(f"command:{name}", traceback.format_exc())
                traceback.print_exc()

    # ----------------------------------------------------------------- 计时
    def _maybe_auto_study(self, now: float) -> None:
        """打断页在屏超过 INTERRUPT_AUTO_STUDY_SEC 还没选择 → 自动开始强制休息。

        打断页本身没有倒计时：如果用户看着它不动，休息永远不开始，
        表现就是“弹窗过 10 分钟还在、限制不解除”。全屏/暂停/密码窗期间不计这段宽限。
        """
        if self.machine.phase != Phase.INTERRUPT:
            self._interrupt_shown_at = None
            return
        shown = self.overlay is not None and self._overlay_kind == "interrupt"
        if not shown:
            return
        if getattr(self, "_interrupt_shown_at", None) is None:
            self._interrupt_shown_at = now
            return
        if self.paused or self.suspended or self.gate_open:
            return
        waited = now - self._interrupt_shown_at
        if waited < INTERRUPT_AUTO_STUDY_SEC:
            return
        self.store.log("interrupt_timeout", shown_sec=round(waited, 1),
                       reason="auto_study", lock_seconds=round(self.cfg.lock_sec, 1))
        self._interrupt_shown_at = None
        self.study_flow(reason="timeout")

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
            try:
                presence = self.source.poll()
            except Exception:
                # 检测失败（win32 临时异常/句柄耗尽）不能把整条 tick 链路带走：
                # 保留上一次现场继续跑，至少计时/落盘/恢复不会静默停摆。
                self._log_error("detect", traceback.format_exc())
                presence = self._last_status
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

            # 检测现场变化（前台/最小化/空闲/去抖结果）：立即落一条，排查“为什么没计时”
            self._log_presence_change(now, presence)

            lock_layer = self.machine.phase == Phase.LOCKED
            # 锁定期倒计时页不算“挡着计时”：锁定期按真实时间倒数，关掉页面也不会偷时间
            was_blocked = (self.paused or self.suspended or self.gate_open or self._overlay_building
                           or (self.overlay is not None and not lock_layer))
            if was_blocked and not lock_layer:
                # 界面挡着/系统暂停的这段时间本来就不计时：动作生效前先封账，
                # 免得“关闭界面那一下”的卡顿把刚授予的延长/新阶段吃掉。
                # 禁看期例外：它是“必须休息满 N 分钟”的硬倒计时，任何界面都不该冻结它，
                # 否则倒计时停在原地 → 压制永不结束（用户看到的“停摆”）。
                self.machine.skip_until(now)
            self._drain_overlay_actions()
            if self._quitting:
                # 本 tick 里点了退出：窗口已撤，剩下的计时/状态都不再需要算
                return
            # 不置顶之后的新漏洞：用户把浏览器切回前台继续看 = 不理会提醒。
            # 打断界面本身不计时，若不收口就等于“关掉提醒即可无限看”。
            # 超过 interrupt_ignore_sec（默认 30s）仍在看，按“我去学习”处理（最小化 + 5 分钟锁定）。
            # foreground 不够：prod 里 foreground_pid 未知（None）时 foreground 默认 True，
            # 浏览器窗口已经关掉也会被当成“还在看”；补 has_window 只收紧这个兜底，
            # 正常路径（浏览器真的开着在前台）行为不变。
            if (self.machine.phase == Phase.INTERRUPT and self.overlay is not None
                    and self._overlay_kind == "interrupt"
                    and float(getattr(self.cfg, "interrupt_ignore_sec", 0.0) or 0.0) > 0
                    and presence.foreground and presence.has_window
                    and (now - self._interrupt_shown_at) >= float(self.cfg.interrupt_ignore_sec)):
                self.store.log("interrupt_ignored",
                               seconds=round(now - self._interrupt_shown_at, 1),
                               phase=self.machine.phase.value, browser_foreground=True,
                               threshold=float(self.cfg.interrupt_ignore_sec))
                self.study_flow(reason="ignored")
            self._maybe_auto_study(now)
            blocked = (self.paused or self.suspended or self.gate_open or self._overlay_building
                       or (self.overlay is not None and not lock_layer))
            if lag >= 1.5:
                # 主线程被短时卡住（冷启动/系统繁忙）：记下来，排查“打断晚到几秒”只靠这个
                self.store.log("tick_lag", seconds=round(lag, 2), phase=self.machine.phase.value,
                               blocked=blocked)
            # 分别传：窗口还在（present）→ 会话继续；此刻前台（counting）→ 才累计。
            # 后台/最小化只暂停计时，不会结束会话，也不会触发“重新问时长”。
            counting_now = self._count_ready and not self.paused and not self.suspended
            session_present = bool(presence.has_window) and not self.paused and not self.suspended
            res = self.machine.tick(now, session_present, blocked, counting=counting_now)

            if res.watched_delta > 0:
                self._pending_watch += res.watched_delta

            for evt in res.events:
                if evt == "session_start":
                    self.store.log("session_start", title=presence.title, pids=list(presence.pids),
                                   reason=presence.reason, **self._session_log_fields(presence))
                    self._flush_watch()
                elif evt == "session_end":
                    self._flush_watch()
                    self.store.log("session_end", seconds=round(self.machine.session_watched, 1),
                                   **self._session_log_fields(presence))
                elif evt == "interrupt":
                    self._interrupt_shown_at = None
                    self._start_mini_rest()
                elif evt == "mini_rest_end":
                    self._end_mini_rest()
                elif evt == "lock_end":
                    self._finish_lock_period()
                elif evt == "lock_begin":
                    self._enter_full_lock()
                elif evt == "session_resume":
                    self.store.log("session_resume", **self._session_log_fields(presence))

            # 全屏压住的提醒：一旦全屏结束就补发一条可读 Toast（每 2s 至多探一次）
            self._tick_pending_reminder(now)

            # 锁定期内用户点开浏览器（前台 + 活跃）→ 挡住，给倒计时/续期页。
            # 只有“禁止查看真的还在生效”（phase=LOCKED 且 lock_left > 0）才干预；
            # 已到期/短暂残留的那一帧不抢窗口，交给 lock_end 正常收尾。
            if self.machine.phase == Phase.LOCKED:
                # 托盘悬停文字跟着倒计时走：面板/提醒页收起后，用户也能一眼看到“还在守护、还剩多久”。
                self._sync_tray_title(int(self.machine.lock_left))
                # 每分钟留一条 lock_tick：日志里能直接看出禁看倒计时在走（排查“不计时”时不用猜）
                mark = int(self.machine.lock_left) // 60
                if mark != getattr(self, "_lock_log_mark", None):
                    self._lock_log_mark = mark
                    self.store.log("lock_tick", remaining=round(self.machine.lock_left, 1))
                if self.overlay is not None and self._overlay_kind == "lock":
                    left = int(self.machine.lock_left)
                    if left != getattr(self, "_lock_shown_left", None):
                        self._lock_shown_left = left
                        if hasattr(self.overlay, "update_spec"):
                            try:
                                self.overlay.update_spec(self.lock_spec())
                            except Exception:
                                pass
                else:
                    by_presence = self._lock_reentry_allowed(now, presence)
                    # 兜底：页面被关掉/宿主挂掉后，休息期内定期把倒计时页摆回来，
                    # 保证“正在禁看、还剩多久”始终看得见（间隔 20s，不是抢窗口）。
                    by_refresh = (self.overlay is None and not self._overlay_building
                                  and self.machine.lock_left > 1.0
                                  and (now - getattr(self, "_lock_last_shown", 0.0)) >= LOCK_REFRESH_GAP)
                    if by_presence or by_refresh:
                        self._lock_reentry_at = now
                        self._lock_reentry_count += 1
                        self.store.log("lock_reentry", count=self._lock_reentry_count,
                                       lock_left=round(self.machine.lock_left, 1),
                                       trigger="presence" if by_presence else "refresh",
                                       foreground=bool(presence.foreground),
                                       minimized=bool(presence.all_minimized))
                        self.show_lock()

            # 提醒/锁定在屏时把浏览器按住；阶段一离开（确认可看/解锁/退出）立即停手
            self._sync_suppression()

            # 休息结束（await_pick）：浏览器一被点开就压回去，并问“这次看多久”
            if self.machine.phase == Phase.AWAIT_PICK:
                boot = self._pick_boot_at > 0.0 and now >= self._pick_boot_at
                if boot:
                    self._pick_boot_at = 0.0
                self._maybe_ask_minutes(now, presence, boot=boot)

            # 提前 45s 预热（真机：到点前 45s 拉起 WebView2，正常 1–3s 完成；机器繁忙时也能赶在
            # 打断前就绪，避免到点时主线程被冷启动卡住）。不在计时/无 Tabbit 时预热，收起即销毁。
            remain = self.machine.next_interrupt_in()
            # 预热宿主只在“马上要打断”时保留：暂停/延长/休息让剩余时间变远时必须及时销毁，
            # 否则一个 WebView2 宿主（约 100MB + 子进程）会一直常驻到退出。
            if (self._web_warm is not None and not self._warm_busy
                    and (remain is None or remain > 60.0)):
                self._close_warm()
                self._warm_started = False
            if (self.cfg.prewarm and remain is not None and remain <= 45
                    and self.overlay is None and not self.gate_open):
                self._warm_started = True
                self._ensure_prewarm()

            # 周期快照放在所有状态推进之后：这一条就是本 tick 结束时的完整现场
            self._log_snapshot(now, presence, lag, blocked)

            if now - self._last_flush >= FLUSH_EVERY:
                self._flush_watch()
            self._save_state()
            if self.on_state_change:
                self.on_state_change()
        except Exception:
            self._log_error("tick", traceback.format_exc())
            traceback.print_exc()
        finally:
            if not self._quitting:
                self._job = self.root.after(TICK_MS, self._tick)

    def _flush_watch(self) -> None:
        if self._pending_watch > 0.2:
            p = self._last_status
            try:
                window_watched = round(self.machine.window_watched(), 1)
            except Exception:
                window_watched = 0.0
            self.store.log("watch", seconds=round(self._pending_watch, 3),
                           session_seconds=round(self.machine.session_watched, 1),
                           since_break=round(self.machine.watched, 1),
                           window_watched=window_watched,
                           phase=self.machine.phase.value,
                           counts=bool(self._count_ready),
                           idle_sec=round(float(p.idle_sec), 1),
                           foreground=bool(p.foreground),
                           minimized=bool(p.all_minimized),
                           hwnd=int(p.window_hwnd))
            self._pending_watch = 0.0
        self._last_flush = time.monotonic()

    # ----------------------------------------------------------- 密集日志
    def _presence_state(self, presence) -> dict:
        """写进快照/变化日志的检测现场（都是标量，方便 grep）。"""
        return {
            "detected": bool(presence.detected),
            "has_window": bool(presence.has_window),
            "counts": bool(presence.counts),
            "debounced": bool(self._count_ready),
            "foreground": bool(presence.foreground),
            "minimized": bool(presence.all_minimized),
            "active": bool(presence.active),
            "windows": int(presence.window_count),
            "instances": int(presence.instances),
            "hwnd": int(presence.window_hwnd),
            "idle_sec": round(float(presence.idle_sec), 1),
            "reason": str(presence.reason or ""),
            "title": str(presence.title or "")[:80],
        }

    def _presence_key(self, presence) -> tuple:
        """判定“状态是否真的变了”的稳定键：不含每秒递增的 idle/reason 文本。"""
        return (bool(presence.detected), bool(presence.has_window), bool(presence.counts),
                bool(self._count_ready), bool(presence.foreground),
                bool(presence.all_minimized), bool(presence.active),
                int(presence.window_count), int(presence.window_hwnd))

    def _session_log_fields(self, presence) -> dict:
        """会话生命周期日志共用字段：把当时的账本和检测现场一起落下。"""
        try:
            window_watched = round(self.machine.window_watched(), 1)
        except Exception:
            window_watched = 0.0
        return {
            "session_seconds": round(self.machine.session_watched, 1),
            "since_break": round(self.machine.watched, 1),
            "window_watched": window_watched,
            "phase": self.machine.phase.value,
            "idle_sec": round(float(getattr(presence, "idle_sec", 0.0) or 0.0), 1),
            "foreground": bool(getattr(presence, "foreground", False)),
            "hwnd": int(getattr(presence, "window_hwnd", 0) or 0),
        }

    def _log_presence_change(self, now: float, presence) -> None:
        key = self._presence_key(presence)
        if self._last_presence_key is None:
            state = self._presence_state(presence)
            self.store.log("presence_change", changed=["initial"], **state)
            self._last_presence_key = key
            self._last_presence_state = state
            self._last_presence_at = now
            return
        if key == self._last_presence_key:
            self._presence_pending_key = None
            return
        if now - self._last_presence_at < PRESENCE_LOG_GAP:
            self._presence_pending_key = key     # 下一 tick 再写，避免抖动刷屏
            return
        state = self._presence_state(presence)
        prev = self._last_presence_state or {}
        changed = [k for k, v in state.items() if k in prev and prev[k] != v]
        self.store.log("presence_change", changed=changed or ["state"], **state)
        self._last_presence_key = key
        self._last_presence_state = state
        self._last_presence_at = now
        self._presence_pending_key = None

    def _log_snapshot(self, now: float, presence, lag: float, blocked: bool) -> None:
        """每 10 秒一条完整现场：即使状态没变化，也能按时间回放。"""
        if now - self._last_snapshot < SNAPSHOT_EVERY:
            return
        self._last_snapshot = now
        m = self.machine
        try:
            window_watched = round(m.window_watched(), 1)
        except Exception:
            window_watched = 0.0
        nxt = m.next_interrupt_in()
        self.store.log(
            "snapshot",
            phase=m.phase.value, state=m.state_code(),
            session_active=bool(m.session_active),
            session_seconds=round(m.session_watched, 1),
            since_break=round(m.watched, 1),
            window_watched=window_watched,
            window_seconds=round(m.cfg.window_sec, 1),
            interval_seconds=round(m.cfg.interval_sec, 1),
            next_interrupt_in=None if nxt is None else round(nxt, 1),
            extra_left=round(m.extra_left, 1),
            lock_left=round(m.lock_left, 1),
            lock_kind=m.lock_kind,
            cycle_used=round(m.cycle_used, 1),
            cycle_cap=round(m.cfg.cycle_cap_sec, 1),
            interrupts=m.interrupts, extends=m.extends, renewals=m.renewals,
            paused=bool(self.paused), suspended=bool(self.suspended),
            suspend_reason=self.suspend_reason,
            gate_open=bool(self.gate_open),
            overlay=bool(self.overlay is not None),
            overlay_kind=self._overlay_kind or "",
            overlay_building=bool(self._overlay_building),
            suppressing=bool(self._suppress_on),
            suppressed_count=int(self._suppress_count),
            lock_reentry_count=int(self._lock_reentry_count),
            status_armed=bool(self.status_window_armed),
            status_visible=bool(self.status_window_visible),
            tick_lag_ms=round(lag * 1000.0, 1),
            blocked=bool(blocked),
            uptime=round(now - self._started_at, 1),
            **self._presence_state(presence),
        )

    def _log_error(self, where: str, detail: str) -> None:
        """异常落盘：同一异常 30 秒内只写一条，并累计被压掉的次数。"""
        try:
            lines = [ln for ln in (detail or "").strip().splitlines() if ln.strip()]
            tail = lines[-1][:160] if lines else "unknown"
            key = f"{where}:{tail}"
            now = time.monotonic()
            last_key, last_at, repeat = getattr(self, "_err_state", ("", 0.0, 0))
            if key == last_key and now - last_at < ERROR_LOG_GAP:
                self._err_state = (last_key, last_at, repeat + 1)
                return
            self._err_state = (key, now, 0)
            self.store.log("error", where=where, detail=(detail or "")[-1600:],
                           repeats=repeat)
        except Exception:
            pass

    def _log_ipc(self, name: str, cmd: dict) -> None:
        """控制通道来过的命令（status 是心跳，不记；其余命令留痕便于复现操作）。"""
        if not name or name == "status":
            return
        try:
            now = time.monotonic()
            log_at = getattr(self, "_ipc_log_at", None)
            if log_at is None:
                log_at = self._ipc_log_at = {}
            if now - log_at.get(name, 0.0) < IPC_LOG_GAP:
                return
            log_at[name] = now
            fields = {}
            for k, v in (cmd or {}).items():
                if k in ("cmd", "overlay", "scene_factory"):
                    continue
                if isinstance(v, str):
                    fields[k] = v[:160]
                elif isinstance(v, (int, float, bool)) or v is None:
                    fields[k] = v
                else:
                    fields[k] = f"<{type(v).__name__}>"
            self.store.log("ipc", cmd=name, **fields)
        except Exception:
            pass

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
            # 锁屏/休眠开始这一刻封账：恢复后不要把整段睡眠按 5s 上限补计进来。
            self.machine.skip_until(time.monotonic())
            self.store.log("system_pause", reason=kind, source=source,
                           since_break=round(self.machine.watched, 1))
            self._save_state()
        elif kind in ("unlock", "resume"):
            if not self.suspended:
                return
            prev = self.suspend_reason
            self.suspended = False
            self.suspend_reason = ""
            self.machine.skip_until(time.monotonic())
            self.store.log("system_resume", reason=prev, source=source,
                           since_break=round(self.machine.watched, 1))
            self._save_state()

    def _machine_config_for(self, cfg: Config, live_interval_sec: float | None, *,
                            preserve_budget: bool) -> MachineConfig:
        """保留本轮入口选择的观看预算：改无关设置不能把 60 分钟重置回文件里的 30 分钟。"""
        mc = MachineConfig.from_config(cfg)
        if preserve_budget and live_interval_sec and live_interval_sec > 0.0:
            mc.interval_sec = float(live_interval_sec)
            mc.window_sec = max(float(mc.window_sec), mc.interval_sec)
        return mc

    def _maybe_reload_config(self) -> None:
        """配置文件改了自动生效（不重启）：下一轮剩余时间按新间隔重算。"""
        new = self.watcher.poll()
        if new is None:
            return
        old = self.cfg.interval_min
        live_sec = self.machine.cfg.interval_sec
        self.cfg = new.normalized()
        # 只有文件里的 interval_min 真的变了才重置本轮预算；改背景/主题/提示音等
        # 其他字段（设置窗会整份保存）必须保留入口已选的 60 分钟。
        file_interval_changed = abs(self.cfg.interval_min - self._config_interval_min) > 1e-9
        if file_interval_changed:
            self._config_interval_min = float(self.cfg.interval_min)
        if hasattr(self.source, "cfg"):
            self.source.cfg = self.cfg
        elif hasattr(self.source, "_cfg"):
            self.source._cfg = self.cfg
        self.machine.cfg = self._machine_config_for(
            self.cfg, live_sec, preserve_budget=not file_interval_changed)
        remain = self.machine.next_interrupt_in()
        self.store.log("config_reload", interval_min=self.cfg.interval_min,
                       previous_interval_min=old, grace_min=self.cfg.grace_min,
                       time_scale=self.cfg.time_scale, window_min=self.cfg.window_min,
                       lock_min=self.cfg.lock_min, mini_rest_sec=self.cfg.mini_rest_sec,
                       cycle_extend_min=self.cfg.cycle_extend_min,
                       idle_max_sec=self.cfg.idle_max_sec,
                       count_when_unfocused=bool(self.cfg.count_when_unfocused),
                       count_when_minimized=bool(self.cfg.count_when_minimized),
                       focus_debounce_sec=self.cfg.focus_debounce_sec,
                       media_exempt=bool(self.cfg.media_exempt),
                       status_window=bool(getattr(self.cfg, "status_window", True)),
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

    def _sync_quit_marker(self, keep: bool) -> None:
        """启动时处理上次退出标记：普通启动清掉；`--keep-cooldown` 时原样保留。"""
        if not keep:
            self.quit_at = 0.0
            self.quit_reason = ""
            return
        snap = self.store.load_state() or {}
        self.quit_at = float(snap.get("quit_at") or 0.0)
        self.quit_reason = str(snap.get("quit_reason") or "")

    def _save_state(self) -> None:
        # 退出字段必须每次随整体 blob 一起写入：只写一次会被下一次 tick 覆盖（刚退就能复活）
        self.store.save_state(state_blob(
            clock.wall_now(), self.machine.snapshot(), self.quit_at, self.quit_reason))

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
                    if self.machine.phase == Phase.LOCKED:
                        # 休息还没结束：倒计时页必须马上回来，否则用户只看到“什么也没发生”
                        self.show_lock()
                        self._notify("锁定页意外关闭，已重新打开",
                                     f"禁看仍在继续，还剩 {human_duration(self.machine.lock_left)}。")
                    elif self.machine.phase == Phase.INTERRUPT:
                        # 打断层宿主被杀/崩溃时，不能只是“恢复计时”——那等于关掉提醒即可无限看。
                        # 按“我去学习”处理：最小化浏览器并进入强制休息，界面立刻有倒计时。
                        self.store.log("overlay_lost", reason="host_exited", action="auto_study")
                        self._notify("打断界面意外关闭", "已按“去学习”处理，开始强制休息。")
                        self.study_flow(reason="host_exited")
                else:
                    self.gate_window = None
                    self.gate_open = False
                    # 拦截失败也不能静默：把“答案没答完就被关掉”记进日志
                    self.store.log("gate_aborted", answered=len(self.gate.answers),
                                   total=len(QUESTIONS), reason="window_destroyed")

    # --------------------------------------------------------------- 打断界面
    def _overlay_rect(self) -> tuple[int, int, int, int]:
        """覆盖层实际落在哪块屏（与 winutil.overlay_bounds / WebOverlay 完全一致）。"""
        from . import winutil

        return winutil.overlay_bounds(getattr(self.cfg, "overlay_monitor", "all"))

    def _scene_size(self) -> tuple[int, int]:
        """Tk 兜底场景必须按“窗口实际尺寸”绘制；按虚拟桌面画会把按钮放到窗外。"""
        _, _, w, h = self._overlay_rect()
        return w, h

    def show_interrupt(self) -> None:
        if self.gate_open or self._quitting:
            return
        self.quiz_answers = None
        self._quiz_recorded = False
        self._flush_watch()
        summary = self.store.summary()
        self.store.log("interrupt", session_seconds=round(self.machine.session_watched, 1),
                       since_break=round(self.machine.watched, 1),
                       window_watched=round(self.machine.window_watched(), 1),
                       interval_seconds=round(self.machine.cfg.interval_sec, 1),
                       cycle_used=round(self.machine.cycle_used, 1),
                       phase=self.machine.phase.value,
                       idle_sec=round(float(self._last_status.idle_sec), 1),
                       foreground=bool(self._last_status.foreground),
                       hwnd=int(self._last_status.window_hwnd))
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
            (vw, vh) = self._scene_size()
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
            try:
                self.overlay = self._create_tk_overlay(scene_factory)
                self._finish_interrupt()
            except Exception as exc:
                self.store.log("overlay_failed", backend="tk",
                               reason=f"{type(exc).__name__}: {exc}")
                self._notify("打断界面没能打开", "已按“去学习”处理，开始强制休息。")
                self.study_flow(reason="overlay_failed")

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
        # 后台建层期间阶段可能已经变了（20s 自动学习/用户选择了延长）：
        # 迟到的倒计时页/打断页不能压在新状态上，否则会出现点不动的假页面。
        machine = getattr(self, "machine", None)
        if machine is not None:
            if kind == "lock" and machine.phase != Phase.LOCKED:
                reason = "phase_changed"
            elif kind == "interrupt" and machine.phase != Phase.INTERRUPT:
                reason = "phase_changed"
        if reason:
            if ov is not None:
                try:
                    ov.close()
                except Exception:
                    pass
            self.store.log("overlay_discarded", reason=reason, phase=getattr(
                getattr(machine, "phase", None), "value", ""))
            return
        if ov is None:
            # 后台没起来（启动失败/超时）：主线程直接建 Tk 兜底，不能再走 create_overlay，
            # 否则它会先重试一遍 WebView2（25s 启动 + 12s 首帧），到点打断会假死几十秒。
            try:
                ov = self._create_tk_overlay(scene_factory)
            except Exception as exc:
                self.store.log("overlay_failed", reason=f"{type(exc).__name__}: {exc}")
                self._notify("打断界面没能打开", "已恢复计时，稍后会再提醒")
                if (machine is not None and machine.phase == Phase.INTERRUPT):
                    # 连 Tk 兜底都建不出来：不能让 phase 永远停在 INTERRUPT（压制会一直
                    # 最小化浏览器、又没有可操作的界面）。按“去学习”收口。
                    self.study_flow(reason="overlay_failed")
                return
        self.overlay = ov
        self._overlay_kind = kind
        self._start_pump()
        if kind == "lock":
            self._finish_lock()
        else:
            self._finish_interrupt()

    def _create_tk_overlay(self, scene_factory):
        """只在主线程创建 Tk 全屏层（web 兜底失败/自检降级时用），不再重试 WebView2。"""
        from . import winutil
        from .ui.overlay import FullscreenOverlay

        bounds = winutil.overlay_bounds(getattr(self.cfg, "overlay_monitor", "all"))
        return FullscreenOverlay(self.root, scene_factory(), self.on_overlay_action, bounds=bounds)

    def _start_pump(self) -> None:
        """覆盖层交互单独走 60ms 快泵：页面按钮点下去不该等 500ms 的 tick 才被看到。"""
        if self._pump_job is None:
            self._pump_job = self.root.after(60, self._pump_overlay)

    def _pump_overlay(self) -> None:
        self._pump_job = None
        if self._quitting or self.overlay is None:
            return
        try:
            self._drain_overlay_actions()
        except Exception:
            self._log_error("overlay_pump", traceback.format_exc())
        finally:
            # 无论如何都要续排：否则一次异常会让按钮快泵永久停摆，交互退化到 500ms tick。
            if self.overlay is not None and not self._quitting:
                self._pump_job = self.root.after(60, self._pump_overlay)

    def _finish_interrupt(self) -> None:
        self.overlay_count += 1
        self._interrupt_shown_at = time.monotonic()
        backend = "web" if hasattr(self.overlay, "webview2") else "tk"
        self._log_overlay_title(backend)
        info = self._overlay_info() or {}
        self.store.log("overlay_shown", kind="interrupt", backend=backend,
                       overlay_count=self.overlay_count,
                       hwnd=info.get("hwnd"), bounds=info.get("bounds"),
                       host_pid=info.get("host_pid"))
        self.log.info("打断 #%d：后端=%s", self.overlay_count, backend)
        self._notify("该休息啦～", f"你在 Tabbit 里已经待了 {human_duration(self.machine.session_watched)}")
        self._capture_interrupt_shot()
        self._on_interrupt_shown()
        self._start_suppression()

    def _fullscreen_probe(self) -> tuple[bool, int | None, dict]:
        """当前是否被全屏压住：SHQueryUserNotificationState 为主，窗口全屏判定做旁证。

        返回 (是否全屏, QUNS 值, 判定证据)，证据只在打断页出现时落一条事件，便于真机回看。
        """
        from . import winutil

        state = notify.notification_state()
        detail: dict = {"qnus": state, "foreground": 0, "prev_foreground": 0, "windows": []}
        try:
            detail["foreground"] = int(winutil.foreground_hwnd() or 0)
        except Exception:
            pass
        detail["prev_foreground"] = int(getattr(self, "_prev_foreground", 0) or 0)
        for hwnd in (detail["prev_foreground"],
                     int(getattr(self._last_status, "window_hwnd", 0) or 0)):
            if hwnd <= 0 or not winutil.window_alive(hwnd):
                continue
            try:
                gate = winutil.exclusive_fullscreen_check(hwnd, self.cfg.window_classes)
            except Exception:
                continue
            detail["windows"].append(gate)
        if notify.fullscreen_from_state(state):
            return True, state, detail
        if any(g.get("ok") for g in detail["windows"]):
            return True, state, detail
        return False, state, detail

    def _fullscreen_now(self) -> tuple[bool, int | None]:
        ok, state, _ = self._fullscreen_probe()
        return ok, state

    def _on_interrupt_shown(self) -> None:
        """打断页刚挂上：被全屏压住时走替代通道（静音留痕 + 可选一声提示音 + 欠账）。"""
        fullscreen, state, detail = self._fullscreen_probe()
        self.store.log("fullscreen_probe", fullscreen=bool(fullscreen), **detail)
        if not fullscreen:
            return
        message = f"你在 Tabbit 里已经待了 {human_duration(self.machine.session_watched)}，先停一下下吧～"
        self._remind_pending = {"title": "该休息啦～", "message": message,
                                "mode": "fullscreen", "at": time.monotonic()}
        beep = bool(getattr(self.cfg, "fullscreen_beep", True)) and bool(
            getattr(self.cfg, "sound_enabled", True))
        self.store.log("reminder_suppressed", mode="fullscreen", qnus=state, beep=beep,
                       session_seconds=round(self.machine.session_watched, 1))
        self.log.info("全屏提醒被压住：发静音 Toast 留痕，提示音=%s", beep)
        if beep:
            ok = notify.play_alert_sound()
            self.store.log("reminder_beep", ok=bool(ok))
        self._toast_async("该休息啦～", message, silent=True, reason="suppressed")

    def _toast_async(self, title: str, message: str, *, silent: bool, reason: str) -> None:
        """Toast 走后台线程：PowerShell 起一次约 1 秒，绝不能卡住 500ms 的 tick。"""
        def work() -> None:
            ok = False
            try:
                ok = bool(notify.send_toast(title, message, silent=silent))
            except Exception:
                ok = False
            self.store.log("reminder_toast", reason=reason, silent=bool(silent), ok=ok)

        threading.Thread(target=work, daemon=True).start()

    def _tick_pending_reminder(self, now: float) -> None:
        pending = self._remind_pending
        if not pending:
            return
        if now - float(pending.get("at") or 0.0) < 1.0:
            return
        if now - self._fs_probe_at < 2.0:
            return
        self._fs_probe_at = now
        fullscreen, _ = self._fullscreen_now()
        if fullscreen:
            return
        self._flush_pending_reminder("fullscreen_end")

    def _flush_pending_reminder(self, reason: str) -> None:
        """补发被压住的提醒：内容明确带“刚才提醒过你”，此时横幅可见。"""
        pending = self._remind_pending
        if not pending:
            return
        self._remind_pending = None
        message = f"刚才提醒过你：{pending.get('message', '')}"
        self.store.log("reminder_delivered", reason=reason, mode=pending.get("mode"),
                       delayed=round(time.monotonic() - float(pending.get("at") or 0.0), 1),
                       silent=False)
        self._toast_async(str(pending.get("title") or "该休息啦～"), message,
                          silent=False, reason=f"deferred:{reason}")

    # ------------------------------------------------------- 提醒期间按住浏览器
    def _suppression_active(self) -> bool:
        """只在“提醒在屏/锁定禁看”这段时间压制；确认可看或解锁后立刻失效。"""
        return (not self._quitting
                and not self.suspended
                and self.machine.phase in (Phase.INTERRUPT, Phase.LOCKED, Phase.AWAIT_PICK))

    def _start_suppression(self) -> None:
        """提醒层/锁定层出现：立即开一轮，并按 200ms 节奏持续按住浏览器。"""
        self._sync_suppression()
        self._schedule_suppress_tick()

    def _schedule_suppress_tick(self) -> None:
        if self._suppress_job is not None or not self._suppression_active():
            return
        try:
            self._suppress_job = self.root.after(SUPPRESS_SCAN_MS, self._suppress_tick)
        except Exception:
            self._suppress_job = None

    def _suppress_tick(self) -> None:
        self._suppress_job = None
        try:
            self._sync_suppression()
            if self._suppression_active():
                self._suppress_scan()
        except Exception:
            self._log_error("suppress", traceback.format_exc())
            self.log.exception("浏览器压制扫描失败")
        finally:
            self._schedule_suppress_tick()

    def _sync_suppression(self) -> None:
        active = self._suppression_active()
        if active == self._suppress_on:
            return
        self._suppress_on = active
        if active:
            self._suppress_at = 0.0
            self._suppress_count = 0
            self._suppress_try_at.clear()
            self._suppress_log_at.clear()
            self._suppress_pid_named.clear()
            self.store.log("browser_suppress_start", phase=self.machine.phase.value)
            self._schedule_suppress_tick()
            return
        self.store.log("browser_suppress_end", phase=self.machine.phase.value,
                       minimized=self._suppress_count)
        self._suppress_try_at.clear()
        self._suppress_log_at.clear()
        self._suppress_pid_named.clear()
        job, self._suppress_job = self._suppress_job, None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass

    def _suppress_targets(self) -> list[int]:
        """所有“现在不该让用户看的”浏览器顶层窗口（含新开的窗口）。

        **按进程归属判定，不按类名白名单判定**：检测器给出的浏览器 pid 最可靠；
        pid 名单缺失/过期时，用窗口所属进程的可执行文件名兜底（`exe_path` 的文件名
        命中 `cfg.process_names`）。实测 Tabbit 除 `Chrome_WidgetWin_1` 外还会出现
        `Chrome_WidgetWin_0` 等类名，只按类名白名单会漏掉真窗口 → 最小化失效。
        """
        from . import winutil
        from .detect import exe_path, normalize_process_name

        status = self._last_status
        pids = {int(p) for p in (getattr(status, "pids", ()) or ()) if p}
        names = {normalize_process_name(n) for n in self.cfg.process_names}
        ov = self.overlay
        ov_hwnd = int(getattr(ov, "hwnd", 0) or 0) if ov is not None else 0
        own = {os.getpid()}
        if ov is not None:
            own.add(int(getattr(getattr(ov, "proc", None), "pid", 0) or 0))
        out: list[int] = []
        seen: set[int] = set()

        def _is_browser(pid: int) -> bool:
            if not pid or pid in own:
                return False
            if pid in pids:
                return True
            cached = self._suppress_pid_named.get(pid)
            if cached is None:
                exe = exe_path(pid)
                cached = bool(exe) and normalize_process_name(os.path.basename(exe)) in names
                self._suppress_pid_named[pid] = cached
            return bool(cached)

        try:
            for win in winutil.top_level_windows(None):
                hwnd = int(win["hwnd"])
                if hwnd in seen or hwnd == ov_hwnd or not win.get("class"):
                    continue
                if not _is_browser(int(win["pid"])):
                    continue
                seen.add(hwnd)
                out.append(hwnd)
        except Exception:
            pass
        # 兜底：检测器认定/打断前的前台窗口（枚举不到时的最后一道保险）
        for hwnd in (self._browser_hwnd(), int(getattr(status, "window_hwnd", 0) or 0)):
            if hwnd and hwnd not in seen and hwnd != ov_hwnd and winutil.window_alive(hwnd):
                seen.add(hwnd)
                out.append(hwnd)
        return out

    def _suppress_scan(self) -> None:
        """扫一遍：只要是未最小化的浏览器窗口，就压回任务栏（绝不关窗口/杀进程）。"""
        from . import winutil

        if self.machine.phase not in (Phase.INTERRUPT, Phase.LOCKED, Phase.AWAIT_PICK):
            # 阶段已离开（禁看结束/选了延长/用户已确认时长）：残留的扫描一次都不许再最小化
            return
        now = time.monotonic()
        if now - self._suppress_at < SUPPRESS_SCAN_MS / 1000.0:
            return
        self._suppress_at = now
        for hwnd in self._suppress_targets():
            try:
                # 已经最小化：什么都不做（幂等，不产生事件）
                if winutil.is_minimized(hwnd):
                    continue
                if now - self._suppress_try_at.get(hwnd, 0.0) < 0.4:
                    continue
                self._suppress_try_at[hwnd] = now
                ok = bool(winutil.minimize_window(hwnd))
            except Exception:
                continue
            if ok:
                self._suppress_count += 1
                if hwnd not in self._suppressed_hwnds:
                    self._suppressed_hwnds.append(hwnd)
                if self.machine.phase == Phase.AWAIT_PICK:
                    # 用户刚把浏览器点开、又被这一扫压回去：立刻问“这次看多久”。
                    # 不能等下一次 presence 轮询——那时窗口已经最小化，前台判据就没了。
                    self._maybe_ask_minutes(now, self._last_status, opened=True)
            # 同一窗口 2 秒内只记一条：连续压制不长出事件风暴
            if now - self._suppress_log_at.get(hwnd, 0.0) < SUPPRESS_EVENT_GAP:
                continue
            self._suppress_log_at[hwnd] = now
            self.store.log("browser_suppress", hwnd=hwnd, ok=ok,
                           phase=self.machine.phase.value,
                           count=self._suppress_count)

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
        info = self._overlay_info() or {}
        self.store.log("overlay_shown", kind="lock", backend=backend,
                       lock_left=round(self.machine.lock_left, 1),
                       hwnd=info.get("hwnd"), bounds=info.get("bounds"),
                       host_pid=info.get("host_pid"))
        self.store.log("lock_layer_shown", lock_left=round(self.machine.lock_left, 1),
                       allowance=round(self.machine.remaining_cycle_allowance(), 1))
        self._start_suppression()

    def _start_mini_rest(self) -> None:
        """看完立刻强制休息 N 秒：最小化浏览器 + 只读倒计时页，期间没有任何“继续看”入口。"""
        try:
            secs = self.machine.start_mini_lock()
        except ValueError:
            # 阶段已被别的动作改掉（例如退出中）：退回普通打断页
            self.show_interrupt()
            return
        self.store.log("mini_rest", seconds=round(secs, 1), phase=self.machine.phase.value)
        self._beep("rest_begin")
        self._minimize_browser("mini_rest")
        self.close_overlay(restore_focus=False, wait=True)
        self._lock_last_shown = 0.0
        self.show_lock()

    def _end_mini_rest(self) -> None:
        """强制休息结束 → 收起倒计时页，给出“继续看 5 分钟 / 去休息”的选择页。"""
        self.store.log("mini_rest_end", phase=self.machine.phase.value)
        self._beep("mini_rest_end")
        self._lock_shown_left = None
        self._sync_tray_title(None)
        self.close_overlay(restore_focus=False, wait=True)
        self._interrupt_shown_at = None
        self.show_interrupt()

    def _enter_full_lock(self) -> None:
        """“继续看 5 分钟”用完：不再给选择，直接进 10 分钟强制休息。"""
        self.store.log("lock_begin", reason="extend_end",
                       seconds=round(max(0.0, self.machine.lock_left), 1))
        self._minimize_browser("extend_end")
        self.close_overlay(restore_focus=False, wait=True)
        self._lock_last_shown = 0.0
        self.show_lock()

    def _maybe_ask_minutes(self, now: float, presence, *, boot: bool = False,
                           opened: bool = False) -> None:
        """休息结束后：浏览器一被点开/回到前台，就再次压回任务栏并问“这次看多久”。

        `boot=True` 只用于“每次启动自动询问”：此时浏览器可能根本没开，也要问。
        `opened=True` 表示压制扫描刚刚抓到“用户点开了浏览器”，不再依赖 presence 前台判据。
        """
        if self._pick_win is not None or now < self._pick_next_at:
            return
        if self.paused or self.suspended or self.gate_open or self._overlay_building:
            return
        if not (boot or opened or getattr(presence, "foreground", False)
                or getattr(presence, "counts", False)):
            return
        self._minimize_browser("await_pick")
        self.store.log("await_pick_ask", phase=self.machine.phase.value, boot=bool(boot))
        self._ask_watch_minutes()

    def _ask_watch_minutes(self) -> None:
        """在守门员自己的进程里弹“这次准备看多久？”，确认后才放行浏览器。"""
        if self._pick_win is not None:
            return
        try:
            from .gate_ui import PickWindow, pick_presets

            top = tk.Toplevel(self.root)
            self._pick_win = PickWindow(top, presets=pick_presets(self.cfg.interval_min),
                                        on_done=self._on_pick_done)
            self.store.log("pick_shown", phase=self.machine.phase.value)
        except Exception:
            self._pick_win = None
            self.store.log("pick_failed", detail=traceback.format_exc(limit=1)[-240:])

    def _on_pick_done(self, result) -> None:
        self._pick_win = None
        result = result or {}
        if result.get("result") != "ok":
            self.store.log("pick_cancel", phase=self.machine.phase.value,
                           reason=result.get("reason") or "cancel")
            self._pick_next_at = time.monotonic() + 2.5
            return
        try:
            minutes = int(result.get("minutes") or 0)
            secs = self.machine.set_watch_limit(minutes * 60.0, scale=self.cfg.time_scale)
        except Exception:
            self.store.log("pick_bad", detail=traceback.format_exc(limit=1)[-200:])
            self._pick_next_at = time.monotonic() + 2.5
            return
        self.cfg.interval_min = secs / 60.0
        self.cfg.window_min = max(float(self.cfg.window_min), secs / 60.0)
        self.store.log("watch_limit", minutes=minutes, seconds=round(secs, 1), source="guard_pick")
        self._pick_boot_at = 0.0
        # 把这一轮压下去的所有浏览器窗口都还回来（浏览器可能有多个顶层窗口，
        # 只还原检测器给的主窗口会留下“还扣在任务栏”的次要窗口）。
        targets = list(self._suppressed_hwnds)
        self._sync_suppression()
        if targets:
            self._restore_suppressed(targets, "pick_ok")
        else:
            self._restore_browser("pick_ok")
        self._sync_suppression()
        self._sync_tray_title(None)
        self._notify(f"这次可以看 {minutes} 分钟", "到点先强制休息 30 秒")

    def _finish_lock_period(self) -> None:
        """10 分钟强制休息结束：浏览器**继续保持最小化**，等用户点开时再问时长。"""
        self._lock_shown_left = None
        self._lock_reentry_at = 0.0
        self._lock_reentry_count = 0
        self._sync_tray_title(None)
        # 禁看期结束也是“提醒该露脸”的时机：把全屏时欠下的那条补发出去
        self._flush_pending_reminder("lock_end")
        if self.overlay is not None and self._overlay_kind == "lock":
            self.close_overlay(restore_focus=False)
        # 不还原浏览器：阶段进入 await_pick，压制继续生效；用户点开时再弹时长选择
        self._pick_next_at = 0.0
        self._pick_boot_at = 0.0
        self._sync_suppression()
        self.store.log("lock_end", phase=self.machine.phase.value, restored=0, kept_minimized=True)
        self._beep("lock_end")
        self._notify("休息结束", "浏览器仍然收着；点开它的时候，会先问你这次看多久")

    def _beep(self, reason: str) -> None:
        """短提示音；受“设置 → 提示音”总开关控制，验收/单测模式不响。"""
        if getattr(self, "test_mode", False) or not bool(getattr(self.cfg, "sound_enabled", True)):
            return
        try:
            from .notify import play_alert_sound

            ok = play_alert_sound()
        except Exception:
            ok = False
        self.store.log("beep", reason=reason, ok=bool(ok))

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
            if not self._warm_event.wait(timeout=20.0):
                # 等超时：迟到的预热宿主不能写回 _web_warm 与冷启动宿主抢同一个 profile。
                self._warm_cancel = True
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
        """只在打断前 45 秒预热 WebView2：既保证到点立刻显示，又不长期占用 ~100MB。"""
        if self.cfg.overlay_backend != "web" or not webview2_version():
            # 没有 web 后端/WebView2：_take_overlay 不能空等 20s；直接说明“没有预热”。
            self._warm_started = False
            self._warm_event.set()
            return
        if self._warm_busy:
            return
        now = time.monotonic()
        if self._warm_failed_at and now - self._warm_failed_at < 30.0:
            # 失败后退避 30 秒：否则 500ms 的 tick 会反复冷启动宿主，进程/线程暴涨。
            self._warm_event.set()
            return
        with self._warm_lock:
            if self._web_warm is not None and self._web_warm.alive:
                return
            self._web_warm = None
        self._warm_busy = True
        self._warm_cancel = False
        self._warm_event.clear()
        import threading

        def work():
            try:
                from . import winutil

                # 预热在后台线程里等，不卡界面；给 45s，机器繁忙/首次冷启动也能拉起来
                ov = WebOverlay(None, bounds=winutil.overlay_bounds(self.cfg.overlay_monitor),
                                start_timeout=45.0)
                with self._warm_lock:
                    if self._quitting or self._warm_cancel:
                        ov.close()
                        return
                    self._web_warm = ov
            except Exception as exc:
                self._warm_failed_at = time.monotonic()
                print(f"[overlay] 预热失败：{exc}", flush=True)
            finally:
                self._warm_busy = False
                self._warm_event.set()

        threading.Thread(target=work, daemon=True).start()

    def interrupt_spec(self, summary) -> dict:
        """给 HTML 界面下发的首屏状态（不依赖 Pillow，渲染在 WebView2 里）。"""
        # 半分钟强制休息结束后才走到这里：此刻才允许“继续看 N 分钟”（每周期额度用完则不再给）
        allow = self.machine.remaining_cycle_allowance()
        opts = [int(round(self.cfg.cycle_extend_min))] if allow > 0.0 else []
        return {
            "theme": self.cfg.theme if self.cfg.theme in ("cream", "night", "sticker") else "cream",
            "title": "先停一下下吧～",
            "minutes": int(round(self.cfg.grace_min)),
            "session": max(1, summary.interrupts),
            "stats": {"count": summary.interrupts, "minutes": max(0, int(summary.watched_sec // 60))},
            "extendOptions": opts,
            "remainingSeconds": None,
            "background": self.cfg.background_image or "",
            "blur": float(self.cfg.background_blur),
            "mode": "interrupt",
            "copy": {"hint": ("可以点“继续看 5 分钟”；不操作的话 20 秒后开始强制休息"
                              if opts else "本周期不能再延长了：20 秒后开始强制休息")},
            "state": self.machine.state_code(),
        }

    def lock_spec(self) -> dict:
        """锁定期倒计时页：只剩剩余禁看秒数（强制休息，不给续期入口）。"""
        summary = self.store.summary()
        mini = (self.machine.lock_kind == "mini")
        return {
            "theme": self.cfg.theme if self.cfg.theme in ("cream", "night", "sticker") else "cream",
            "title": f"先停 {int(round(self.cfg.mini_rest_sec))} 秒" if mini else "现在还不能看",
            "minutes": 0,
            "session": max(1, summary.interrupts),
            "stats": {"count": summary.interrupts, "minutes": max(0, int(summary.watched_sec // 60))},
            "extendOptions": [],
            "remainingSeconds": round(max(0.0, self.machine.lock_left), 1),
            "background": self.cfg.background_image or "",
            "blur": float(self.cfg.background_blur),
            "mode": "lock",
            "copy": {"hint": ("强制休息 30 秒：休息完才可以选择“继续看 5 分钟”" if mini else
                              "强制休息中：这页可以关，但浏览器会被最小化，倒计时照常走")},
            "state": self.machine.state_code(),
        }

    def show_lock(self) -> None:
        """用户在锁定期里点开浏览器 → 全屏倒计时页（挡住内容，只能等倒计时结束）。"""
        if self._quitting or self.gate_open or self.overlay is not None or self._overlay_building:
            return
        if self.machine.phase != Phase.LOCKED:
            return
        spec = self.lock_spec()
        self._overlay_title = str(spec.get("title") or "")
        mini = (self.machine.lock_kind == "mini")
        mins = int(round(self.cfg.lock_min))
        if mini:
            body = [f"看完一段，先强制休息 {int(round(self.machine.lock_left))} 秒。",
                    "休息完才可以选择“继续看 5 分钟”，现在不能跳过。"]
            foot = "这半分钟不能跳过：倒计时结束会把时间还给你"
        else:
            body = [f"这 {mins} 分钟是强制休息：期间打开浏览器会被最小化。",
                    "倒计时结束会自动把浏览器还给你。"]
            foot = "这页可以关：点叉或按 Esc 关掉，但浏览器仍然是锁着的"
        options = spec["extendOptions"]

        def scene_factory():
            (vw, vh) = self._scene_size()
            return build_interrupt_scene(
                (vw, vh),
                session_text=human_duration(self.machine.lock_left),
                today_text=self.store.summary().watched_text,
                today_interrupts=self.store.summary().interrupts,
                today_extends=self.store.summary().extends,
                grace_min=self.cfg.grace_min,
                extend_options=options,
                background=self.cfg.background_image,
                headline=str(spec.get("title") or "现在还不能看"),
                body_lines=body,
                foot_line=foot,
                mode="lock",
            )

        self._prev_foreground = 0
        self._overlay_kind = "lock"
        self._lock_last_shown = time.monotonic()
        self.store.log("lock_layer_request", lock_left=round(self.machine.lock_left, 1),
                       extendable=False, options=options)
        if getattr(self.cfg, "overlay_backend", "web") == "web" and not self.ui_safe:
            self._overlay_building = True
            import threading

            threading.Thread(target=self._build_web_overlay, args=(spec, scene_factory, "lock"),
                             daemon=True).start()
        else:
            self.overlay = self._create_tk_overlay(scene_factory)
            self._finish_lock()

    def _lock_reentry_allowed(self, now: float, presence: Presence) -> bool:
        """锁定期自动重弹倒计时页的唯一闸门。

        - 必须“禁止查看”真的还在生效（LOCKED 且 lock_left > 0）；
        - 计时口径与计时层完全一致：要求 presence.counts（原始判据，默认只看前台/最小化）与
          去抖后的 `_count_ready` 同时为真。只盯去抖值会在
          用户刚关掉这页（同一 tick 里浏览器被最小化）时用上一秒的旧值再弹一次；
          只盯原始值又会在快速 Alt-Tab 上闪弹。两者同真才说明“计时层确实在计时”；
        - 仍要求有真实可见的浏览器窗口：prod 里“进程不存在”时 foreground 默认 True，
          只看前台/计时会在浏览器关掉以后还反复弹页抢窗口；
        - 5 秒冷却：刚关掉这页就立刻盖回来会像失控的抢窗口循环。
        """
        return (self.machine.phase == Phase.LOCKED
                and float(self.machine.lock_left) > 0.0
                and bool(presence.detected) and bool(presence.has_window)
                and bool(presence.counts) and bool(self._count_ready)
                and not self.gate_open and not self._overlay_building
                and (self._lock_reentry_at <= 0.0
                     or (now - self._lock_reentry_at) >= LOCK_REENTRY_GAP))

    def show_current_overlay(self) -> None:
        """恢复入口（托盘双击/菜单）：把“现在正在拦你”的那一页拿回来，并说清还剩多久。

        只做用户主动要求的事：不会重复记打断、不会改计时、不会抢前台。
        """
        if self._quitting or self.gate_open:
            return
        lock_active = (self.machine.phase == Phase.LOCKED
                       and float(self.machine.lock_left) > 0.0)
        if lock_active:
            self.store.log("restore_entry", target="lock",
                           lock_left=round(self.machine.lock_left, 1),
                           overlay=self.overlay is not None)
            if self.overlay is None and not self._overlay_building:
                self._lock_reentry_at = time.monotonic()
                self.show_lock()
            self._notify("禁止查看还在继续",
                         f"还剩 {human_duration(self.machine.lock_left)}。"
                         "这页随时可以从托盘再打开。")
            return
        if self.machine.phase == Phase.INTERRUPT and self.overlay is not None:
            self.store.log("restore_entry", target="interrupt", overlay=True)
            self._notify("提醒页就在屏幕上", "先做出选择：我去学习 / 再看一会儿。")
            return
        self.store.log("restore_entry", target="none", phase=self.machine.phase.value)
        self._notify("现在没有在拦你", "没有进行中的禁止查看。")

    def _ensure_status_window(self) -> bool:
        if self.status_window is not None:
            return True
        try:
            from .ui.status_window import StatusWindow

            self.status_window = StatusWindow(self.root, self,
                                              on_visibility=self._on_status_visibility)
            return True
        except Exception:
            self.status_window = None
            self.store.log("status_window_failed")
            self.log.exception("创建状态窗失败")
            return False

    def arm_status_window(self, *, persist: bool = False) -> None:
        """启用“鼠标碰到屏幕右边缘自动滑出”的状态窗（启用时仍保持隐藏）。"""
        if not self._ensure_status_window():
            return
        try:
            self.status_window.arm()
        except Exception:
            self.log.exception("启用边缘状态窗失败")
            return
        was_armed = bool(getattr(self, "status_window_armed", False))
        self.status_window_armed = True
        if not was_armed:
            self.store.log("status_window_arm", armed=True)
        if persist and not bool(getattr(self.cfg, "status_window", True)):
            self._persist_status_window(True)

    def disarm_status_window(self, *, persist: bool = True) -> None:
        was_armed = bool(getattr(self, "status_window_armed", False))
        self.status_window_armed = False
        if self.status_window is not None:
            try:
                self.status_window.disarm()
            except Exception:
                pass
        if was_armed:
            self.store.log("status_window_arm", armed=False)
        if persist and bool(getattr(self.cfg, "status_window", True)):
            self._persist_status_window(False)

    def show_status_window(self) -> None:
        """手动/诊断：立即滑出状态窗（同时确保边缘触发已启用）。"""
        self.arm_status_window()
        if self.status_window is not None:
            try:
                self.status_window.show_now()
            except Exception:
                self.log.exception("显示状态窗失败")

    def hide_status_window(self) -> None:
        if self.status_window is not None:
            try:
                self.status_window.hide_now(instant=True)
            except Exception:
                pass

    def toggle_status_window(self) -> None:
        if bool(getattr(self, "status_window_armed", False)):
            self.disarm_status_window()
        else:
            self.arm_status_window(persist=True)

    def _on_status_visibility(self, visible: bool) -> None:
        """边缘滑出/缩回：只更新显示状态，不影响“是否启用”。"""
        visible = bool(visible)
        if visible == bool(getattr(self, "status_window_visible", False)):
            return
        self.status_window_visible = visible
        try:
            self.store.log("status_window_visible", visible=visible,
                           armed=bool(getattr(self, "status_window_armed", False)))
        except Exception:
            pass

    def _persist_status_window(self, enabled: bool) -> None:
        self.cfg.status_window = bool(enabled)
        try:
            from .config import save_config

            save_config(self.cfg, self.store.config_path)
            self.watcher.baseline()
        except Exception:
            self.log.exception("保存状态窗开关失败")
        self.store.log("status_window", enabled=bool(enabled))

    def open_settings(self) -> None:
        """托盘/面板入口：打开设置窗（单次观看时长 / 休息间隔 / 背景 / 主题）。

        设置窗保存后会写 config.json 并叫醒守门员重载；这里再兜底同步一次，
        保证面板文案和计时节奏立刻按新值走。窗口已在 → 只把它提到前面。
        """
        if self._settings_win is not None:
            try:
                self._settings_win.win.deiconify()
                self._settings_win.win.lift()
                self._settings_win.win.focus_force()
                return
            except Exception:
                self._settings_win = None
        try:
            from .gate_ui import SettingsWindow

            self._settings_win = SettingsWindow(
                self.root, config_path=self.store.config_path, data_dir=self.store.dir,
                on_close=self._on_settings_closed)
            self.store.log("settings_open", source="guard")
        except Exception:
            self._settings_win = None
            self.store.log("settings_failed", detail=traceback.format_exc(limit=1)[-240:])
            self.log.exception("打开设置窗失败")

    def _on_settings_closed(self, saved: bool) -> None:
        self._settings_win = None
        if not saved:
            return
        try:
            from .config import load_config

            self.apply_config(load_config(self.store.config_path))
        except Exception:
            self.log.exception("设置保存后重载配置失败")
        self.store.log("settings_applied", interval_min=self.cfg.interval_min,
                       lock_min=self.cfg.lock_min, mini_rest_sec=self.cfg.mini_rest_sec,
                       background=bool(self.cfg.background_image), theme=self.cfg.theme)
        self._sync_tray_title(None)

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
        if key == "extend_grace" or key.startswith("extend:"):
            minutes = (self.cfg.grace_min if key == "extend_grace"
                       else float(key.split(":", 1)[1]))
            if self.machine.phase == Phase.LOCKED:
                # 强制休息：禁看期内不提供任何续期入口；旧页面/连点发来的请求也拒绝
                self.do_renew(minutes, kind="grace" if key == "extend_grace" else "lock")
            elif key == "extend_grace":
                self.do_extend(self.cfg.grace_min, kind="grace")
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
        if prev and winutil.window_alive(prev):
            return prev
        # 浏览器被我们压进任务栏后，检测器的「可见窗口」会给 0：用压制期记下的窗口兜底，
        # 否则禁看期结束根本找不到要还原的那扇窗。
        for cand in reversed(self._suppressed_hwnds):
            if cand and winutil.window_alive(int(cand)):
                return int(cand)
        return hw

    def _minimize_browser(self, reason: str) -> bool:
        from . import winutil

        if self.machine.phase not in (Phase.INTERRUPT, Phase.LOCKED, Phase.AWAIT_PICK):
            # 压制只属于“提醒在屏 / 禁看期 / 休息结束等确认”。阶段已经放行后再有调用
            # （迟到的事件、定时器残留）一次都不许执行，否则用户一开浏览器就被按回任务栏。
            self.store.log("browser_minimize_skipped", hwnd=0, reason=reason, why="phase_released")
            return False
        hw = self._browser_hwnd()
        if not hw:
            self.store.log("browser_minimize", hwnd=0, ok=False, reason=reason)
            return False
        if hw not in self._suppressed_hwnds:
            # 不管这次是否又调了一次 minimize，都要记住这扇窗：禁看期结束要还给用户
            self._suppressed_hwnds.append(hw)
        # 已经在最小化/刚最小化过：不再重复调用。否则用户每次点开再关掉都会被“啪”一下，
        # 看起来就像失控的抢窗口循环。
        now = time.monotonic()
        if winutil.is_minimized(hw):
            self.store.log("browser_minimize_skipped", hwnd=hw, reason=reason, why="already_iconic")
            return True
        if now - self._minimize_at < 1.0:
            self.store.log("browser_minimize_skipped", hwnd=hw, reason=reason, why="cooldown")
            return True
        self._minimize_at = now
        ok = winutil.minimize_window(hw)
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

    def _restore_suppressed(self, hwnds: list[int], reason: str) -> int:
        """把这一轮被压制过（最小化过）的浏览器窗口还原，并拉回前台。

        禁看期结束必须“把浏览器还给用户”：不只是关掉倒计时页。名单为空时退回
        `_browser_hwnd()` 再试一次（例如窗口是别处最小化的）。
        """
        from . import winutil

        targets = [int(h) for h in hwnds if h and winutil.window_alive(int(h))]
        if not targets:
            hw = self._browser_hwnd()
            if hw and winutil.window_alive(hw):
                targets = [int(hw)]
        done = 0
        for hwnd in targets:
            try:
                if winutil.restore_window(hwnd):
                    done += 1
            except Exception:
                continue
        if targets:
            try:
                winutil.force_foreground(targets[-1])
            except Exception:
                pass
        self._suppressed_hwnds = []
        self.store.log("browser_restore", hwnd=targets[-1] if targets else 0, ok=bool(done),
                       reason=reason, restored=done, targets=len(targets))
        return done

    def study_flow(self, reason: str = "study") -> None:
        """点「我去学习」：浏览器最小化（不关闭）+ 进强制禁看期。"""
        if self.machine.phase != Phase.INTERRUPT:
            self.store.log("study_ignored", phase=self.machine.phase.value, reason=reason)
            return
        self.machine.resolve_study()
        # 新的一段禁看期：重弹计数清零（这一段的干预次数要能单独回看）
        self._lock_reentry_at = 0.0
        self._lock_reentry_count = 0
        self._lock_log_mark = None
        self.store.log("study", session_seconds=round(self.machine.session_watched, 1),
                       lock_seconds=round(self.machine.lock_left, 1), reason=reason)
        self._minimize_browser(reason)
        # 不把前台还回去：浏览器已经最小化，焦点留在任务栏
        self.close_overlay(restore_focus=False, wait=True)
        # 禁看一开始就把倒计时页摆出来：休息多久、还剩多少，必须一眼看得见
        self._lock_last_shown = 0.0
        self.show_lock()
        self._flush_watch()
        self._notify("去学习啦",
                     f"浏览器已最小化，{int(round(self.cfg.lock_min))} 分钟内不能再看；"
                     "双击托盘图标可以随时看还剩多久。")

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
            # 不能“窗口一没就不知道还在不在跑”：明确告诉用户去了哪、还剩多久、怎么找回。
            left = human_duration(self.machine.lock_left)
            self._notify("已收起提醒，禁止查看还在继续",
                         f"浏览器已最小化，还剩 {left}。想再看这页：双击托盘图标。")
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
        # 点了就有反应：先把弹层从屏幕上撤掉（SW_HIDE，跨进程同步），再去还原浏览器。
        # 旧顺序是先还原浏览器、再走 WebView2 优雅收尾，窗口在屏幕上卡 2–3 秒点不动。
        self._instant_hide()
        self.store.log("dev_exit_ui_hidden", ms=round((time.monotonic() - t0) * 1000.0, 1))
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
            events: list[str] = []
            if not self.machine.session_active:
                events = self.machine.tick(now, True).events
            # tick 可能已经自然触发打断：不能再 fire 一次，否则 interrupts 记两次。
            if "interrupt" not in events:
                self.machine.fire_interrupt(now)
            self.show_interrupt()

    def close_overlay(self, wait: bool = False, restore_focus: bool = True) -> None:
        """收起全屏层并销毁 WebView2 宿主（按需创建/销毁，空闲时不常驻）。"""
        ov = self.overlay
        if ov is None:
            return
        kind = self._overlay_kind or ""
        backend = "web" if hasattr(ov, "host_pid") else "tk"
        t0 = time.monotonic()
        self.overlay = None
        self._overlay_kind = ""
        if self._pump_job is not None:
            try:
                self.root.after_cancel(self._pump_job)
            except Exception:
                pass
            self._pump_job = None
        try:
            ov.close()
            if wait and hasattr(ov, "wait_exit"):
                ov.wait_exit(1.5)
        except Exception:
            pass
        self.store.log("overlay_closed", kind=kind, backend=backend, wait=bool(wait),
                       restore_focus=bool(restore_focus),
                       ms=round((time.monotonic() - t0) * 1000.0, 1))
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
        # 让仍在后台构建的预热线程在完成时看到取消标记并立刻关宿主，避免孤儿进程。
        self._warm_cancel = True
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
        # 半分钟强制休息期间浏览器被最小化了：选“继续看”要把窗口还回来
        targets = list(self._suppressed_hwnds)
        self._sync_suppression()
        if targets:
            self._restore_suppressed(targets, "extend")
        self._notify(f"再看 {int(minutes)} 分钟", "到点我会再来叫你～")
        self._save_state()

    def do_renew(self, minutes: float, kind: str = "lock") -> None:
        """锁定期续期入口：强制休息期间不续期（后台/旧页面发来的请求一律拒绝并留痕）。"""
        if self.machine.phase != Phase.LOCKED:
            self.store.log("renew_ignored", phase=self.machine.phase.value, kind=kind)
            return
        self.store.log("renew_blocked", minutes=round(minutes, 1), kind=kind,
                       reason="locked_forced", lock_left=round(self.machine.lock_left, 1))

    # ----------------------------------------------------------------- 退出三问
    def request_quit(self, source: str = "unknown") -> None:
        if self._quitting:
            return
        if self.gate_open:
            return
        self._quit_source = str(source or "unknown")
        self._gate_return_to_overlay = self.overlay is not None
        self._gate_return_kind = self._overlay_kind or ""
        self.close_overlay(restore_focus=False)  # 三问界面马上接管前台
        self.gate.reset()
        self.gate_open = True
        self.store.log("quit_request", source=source)
        self._render_gate()

    def _render_gate(self) -> None:
        ok = self.gate.is_complete
        scene = build_quit_scene(
            self._scene_size(),
            questions=[(q.id, q.text) for q in QUESTIONS],
            answers=dict(self.gate.answers),
            enabled_keys={f"answer:{q.id}:{v}" for q in QUESTIONS for v in ("yes", "no")} | ({"confirm_quit"} if ok else set()),
            background=self.cfg.background_image,
        )
        if self.gate_window is None:
            self.gate_window = FullscreenOverlay(self.root, scene, self.on_gate_action,
                                                 bounds=self._overlay_rect())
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
            kind = self._gate_return_kind
            was_open = self._gate_return_to_overlay
            self._gate_return_to_overlay = False
            self._gate_return_kind = ""
            # 取消三问要恢复“原来正在拦你的那一页”：锁定期恢复锁页，
            # 不能一律 show_interrupt（LOCKED 下会得到一个点不动的假打断页）。
            if was_open and kind == "lock" and self.machine.phase == Phase.LOCKED:
                self.show_lock()
            elif was_open and kind == "interrupt" and self.machine.phase == Phase.INTERRUPT:
                self.show_interrupt()

    def close_gate(self) -> None:
        if self.gate_window is not None:
            self.gate_window.close()
            self.gate_window = None
        self.gate_open = False

    def finish_quit(self, reason: ExitReason | None = None) -> None:
        """三问答完/开发者退出才走到这里：落盘 + 结算 -> 真正退出。

        **必须“点了就有反应”**：先同步撤掉所有可见窗口（几十毫秒），再落盘；
        托盘的收起与 WebView2 宿主的结束全部挪到后台线程，1.2 秒强杀只作兜底。
        旧实现把 close_overlay(wait=True) / _close_warm(wait=True) / tray.stop() 全放在
        Tk 主线程上，宿主退出慢时界面直接假死（用户看到的就是“卡很久才退出”）。
        """
        if self._quitting:
            return
        t0 = time.monotonic()
        self._quitting = True  # 先挡重入：退出只执行一次
        print("[quit] 开始退出收尾", file=sys.stderr, flush=True)
        # 0) 点了就有反应：所有可见窗口立刻撤掉（同步 SW_HIDE / Tk withdraw），
        #    之后的落盘、托盘、WebView2 收尾都不再让用户看到一块点不动的画面。
        self._instant_hide()
        self.store.log("quit_timing", stage="hidden",
                       ms=round((time.monotonic() - t0) * 1000.0, 1))
        ov = self.overlay
        warm = self._web_warm
        if reason is None:
            reason = classify_quiz_exit(self._quit_source, self.machine.state_code())
        blob = quit_blob(reason, clock.wall_now())
        self.quit_at = float(blob["quit_at"])
        self.quit_reason = str(blob["quit_reason"])
        self.store.log("quit_reason", reason=self.quit_reason, quit_at=self.quit_at,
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
        # 1) 同步：把能看见的窗口立刻收掉（close() 只发命令，不等子进程）
        self.close_gate()
        self.close_overlay(wait=False, restore_focus=False)
        self._close_warm(wait=False)
        # 2) 宿主进程不再等 WebView2 优雅收尾：窗口已撤，直接结束它（数据已落盘）
        for item in (ov, warm):
            if item is not None and hasattr(item, "kill_now"):
                try:
                    item.kill_now()
                except Exception:
                    pass
        self.store.log("quit_teardown", stage="windows_closed",
                       elapsed=round(time.monotonic() - t0, 3))
        print(f"[quit] 窗口已收（{round(time.monotonic() - t0, 3)}s）", file=sys.stderr, flush=True)
        # 3) 兜底：数据已落盘，之后任何一步卡住都强行结束进程（只兜底，正常由后台收尾自己退）
        self._hard_exit_guard(1.2)
        # 4) 异步：托盘/电源监听/控制通道这些可能阻塞的收尾；做完立刻 os._exit
        threading.Thread(target=self._teardown_worker, args=(t0,), daemon=True).start()

    def _instant_hide(self) -> None:
        """退出瞬间让所有可见窗口从屏幕上消失（同步、无等待、不销毁）。

        - WebView2 宿主是别的进程：用 SW_HIDE 撤窗，跨进程可用；
        - Tk 的问卷/面板/主窗：withdraw 立即生效。
        销毁/杀进程放到后台，避免 WebView2 teardown 把界面冻在屏幕上。
        """
        from . import winutil

        ov = self.overlay
        if ov is not None:
            try:
                if hasattr(ov, "hide_now"):
                    ov.hide_now()
                elif hasattr(ov, "win"):
                    ov.win.withdraw()
            except Exception:
                pass
        if self.gate_window is not None:
            try:
                self.gate_window.win.withdraw()
            except Exception:
                pass
        if self.panel is not None:
            try:
                self.panel.root.withdraw()
            except Exception:
                pass
        try:
            self.root.withdraw()
        except Exception:
            pass

    def _teardown_worker(self, t0: float) -> None:
        for name, fn in (("tray", lambda: self.tray.stop() if self.tray is not None else None),
                         ("power", self._stop_power),
                         ("server", lambda: self.server.stop() if self.server is not None else None)):
            try:
                fn()
            except Exception as exc:
                self.store.log("quit_teardown_error", step=name,
                               error=f"{type(exc).__name__}: {exc}")
            self.store.log("quit_timing", stage=name,
                           ms=round((time.monotonic() - t0) * 1000.0, 1))
        # 托盘/控制通道都已收：直接结束进程（不进入解释器收尾，避免再等 WebView2/线程）
        try:
            sys.stderr.flush()
            sys.stdout.flush()
        except Exception:
            pass
        self.store.log("quit_timing", stage="exit",
                       ms=round((time.monotonic() - t0) * 1000.0, 1))
        os._exit(0)

    def _poll_quit(self) -> None:
        """退出态下主线程只处理“销毁窗口”，其余命令一律丢弃（不再建界面）。"""
        while True:
            try:
                item = self.commands.get_nowait()
            except Exception:
                return
            if isinstance(item, dict) and item.get("cmd") == "overlay_ready":
                # 退出中：后台刚建好的宿主必须立刻关掉，否则 1.2s 强杀会留下孤儿 WebView2。
                late = item.get("overlay")
                if late is not None:
                    try:
                        late.close()
                    except Exception:
                        pass
                continue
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
        live_sec = self.machine.cfg.interval_sec
        new = cfg.normalized()
        file_interval_changed = abs(new.interval_min - self._config_interval_min) > 1e-9
        self.cfg = new
        if file_interval_changed:
            self._config_interval_min = float(new.interval_min)
        try:
            save_config(self.cfg, self.store.config_path)
        except OSError:
            # 配置目录不可写时仍然让本次设置在内存里生效，不能因此打断设置流程。
            self.log.exception("保存配置失败")
        self.watcher.baseline()  # 自己写的，不触发热更新
        if hasattr(self.source, "cfg"):
            self.source.cfg = self.cfg
        elif hasattr(self.source, "_cfg"):
            self.source._cfg = self.cfg
        self.machine.cfg = self._machine_config_for(
            self.cfg, live_sec, preserve_budget=not file_interval_changed)

    # ------------------------------------------------------------------- 其它
    def _notify(self, title: str, message: str) -> None:
        if self.tray is not None:
            try:
                self.tray.notify(title, message)
            except Exception:
                pass

    def _sync_tray_title(self, left: int | None) -> None:
        """禁看期间托盘悬停文字写明“仍在守护 + 还剩多久”；不在禁看时恢复默认标题。

        用户点掉提醒页/收起面板后，托盘是唯一一直可见的“还在跑”的标记，
        这里必须能让用户一眼确认程序没退出、还在拦。
        """
        if self.tray is None:
            return
        text = "Tabbit Guard"
        if left is not None and left > 0:
            text = f"Tabbit Guard · 仍在守护（禁止查看还剩 {human_duration(left)}）"
        if text == getattr(self, "_tray_title", None):
            return
        self._tray_title = text
        try:
            self.tray.set_title(text)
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
                    "status_window": bool(self.status_window_visible),
                    "status_window_armed": bool(getattr(self, "status_window_armed", False)),
                    "tray_title": getattr(self, "_tray_title", "Tabbit Guard"),
                    "remind_pending": bool(self._remind_pending),
                    "suppressing": bool(self._suppress_on),
                    "suppressed_count": int(self._suppress_count),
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
                       "count_when_minimized": self.cfg.count_when_minimized,
                       "count_when_unfocused": self.cfg.count_when_unfocused,
                       "fullscreen_beep": self.cfg.fullscreen_beep,
                       "sound_enabled": self.cfg.sound_enabled,
                       "time_scale": self.cfg.time_scale,
                       "window_min": self.cfg.window_min, "lock_min": self.cfg.lock_min,
                       "cycle_extend_min": self.cfg.cycle_extend_min, "idle_max_sec": self.cfg.idle_max_sec,
                       "media_exempt": self.cfg.media_exempt,
                       "focus_debounce_sec": self.cfg.focus_debounce_sec, "dev_exit": self.cfg.dev_exit,
                       "interval_seconds": round(self.cfg.interval_sec, 1),
                       "watch_limit_min": round(self.cfg.interval_sec / 60.0, 1),
                       "mini_rest_sec": self.cfg.mini_rest_sec,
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
        job, self._suppress_job = self._suppress_job, None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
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
