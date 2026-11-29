"""密码窗（Tk）：掩码输入、再试一次、30 秒冷却、Esc/关闭/空闲取消。

沿用现有可爱风：奶油底 + 珊瑚主色 + 站酷快乐体（缺失时退回微软雅黑）。
窗口本身只用 Tk（冷启动毫秒级），不碰 WebView2，也不写任何临时文件。
"""
from __future__ import annotations

import ctypes
import os
import queue
import time
import tkinter as tk
import tkinter.font as tkfont

from . import gate_store
from .auth_state import AuthGate, idle_timed_out

IDLE_ENV = "TABBIT_GUARD_AUTH_IDLE"
COOLDOWN_ENV = "TABBIT_GUARD_AUTH_COOLDOWN"

CREAM = "#FFF8F1"
WHITE = "#FFFFFF"
INK = "#3F3733"
INK_SOFT = "#5C504A"
MUTED = "#8D7C74"
CORAL = "#FF7E6B"
CORAL_DEEP = "#EE604F"
CORAL_SOFT = "#FFCDC3"
SAND = "#F6E8DC"

_family: str | None = None


def _font_family() -> str:
    global _family
    if _family is not None:
        return _family
    name = "Microsoft YaHei UI"
    try:
        from .paths import font_path

        path = font_path()
        if path.exists():
            ctypes.windll.gdi32.AddFontResourceExW(str(path), 0x10, 0)
            families = set(tkfont.families())
            for cand in ("ZCOOL KuaiLe", "站酷快乐体"):
                if cand in families:
                    name = cand
                    break
    except Exception:
        pass
    _family = name
    return name


def tk_face(size: int, bold: bool = False) -> tuple:
    return (_font_family(), size, "bold" if bold else "normal")


def _env_float(name: str, default: float) -> float:
    try:
        raw = os.environ.get(name)
        return float(raw) if raw else float(default)
    except Exception:
        return float(default)


class AuthWindow:
    """一个小而安静的密码窗；结果为 ok / cancel，不产生任何浏览器进程。"""

    def __init__(self, root: tk.Tk, *, mode: str, verify, save=None, commands=None,
                 idle_sec: float | None = None, cooldown_sec: float | None = None,
                 guard_note: str = "") -> None:
        self.root = root
        self.mode = mode
        self.save = save
        self.commands: "queue.Queue[dict]" = commands or queue.Queue()
        self.idle_sec = float(idle_sec if idle_sec is not None else _env_float(IDLE_ENV, 60.0))
        self.cooldown_sec = float(cooldown_sec if cooldown_sec is not None
                                 else _env_float(COOLDOWN_ENV, 30.0))
        self.gate = AuthGate(verify, cooldown_sec=self.cooldown_sec)
        self.result: dict | None = None
        self.last_activity = time.monotonic()
        self.message = ""
        self._busy = False
        self._closed = False
        self.entries: list[tk.Entry] = []
        self._build(guard_note)
        self.root.after(80, self._tick)

    # ------------------------------------------------------------------ UI
    def _build(self, guard_note: str) -> None:
        self.root.title("Tabbit Guard · 密码")
        self.root.configure(bg=CREAM)
        self.root.resizable(False, False)
        self.root.geometry("440x340")
        # 密码窗不置顶：只做普通窗口，靠 lift + 键盘焦点，不压在其他程序之上
        self.root.attributes("-topmost", False)
        self.root.protocol("WM_DELETE_WINDOW", lambda: self.close("close"))
        self.root.bind("<Escape>", lambda _e: self.close("esc"))
        self.root.bind("<Key>", self._activity)
        self.root.bind("<Button-1>", self._activity)

        head = tk.Frame(self.root, bg=CREAM)
        head.pack(fill="x", padx=28, pady=(26, 6))
        title = "先对一下暗号" if self.mode == "unlock" else "第一次用，先设个暗号"
        tk.Label(head, text=title, font=tk_face(19, True), fg=CORAL_DEEP, bg=CREAM).pack(anchor="w")
        subtitle = ("输入密码后才能打开 Tabbit" if self.mode == "unlock"
                    else "两次输入要一致；只存摘要，不存明文")
        tk.Label(head, text=subtitle, font=tk_face(10), fg=MUTED, bg=CREAM).pack(anchor="w", pady=(2, 0))

        card = tk.Frame(self.root, bg=WHITE, highlightbackground=CORAL_SOFT, highlightthickness=2)
        card.pack(fill="x", padx=28, pady=(10, 6))
        inner = tk.Frame(card, bg=WHITE)
        inner.pack(padx=16, pady=14)
        rows = 1 if self.mode == "unlock" else 2
        for i in range(rows):
            ent = tk.Entry(inner, show="*", font=tk_face(15), width=18, justify="center",
                           relief="flat", bg=WHITE, fg=INK, insertbackground=CORAL_DEEP,
                           highlightthickness=0)
            ent.grid(row=i, column=0, pady=(0 if i == 0 else 8, 0))
            ent.bind("<Return>", lambda _e: self.submit())
            self.entries.append(ent)
            if self.mode == "setup":
                tk.Label(inner, text=("密码" if i == 0 else "再输一遍"), font=tk_face(9),
                         fg=MUTED, bg=WHITE).grid(row=i, column=1, padx=(10, 0), sticky="w")

        self.message_var = tk.StringVar(value="")
        self.msg = tk.Label(self.root, textvariable=self.message_var, font=tk_face(10, True),
                            fg=CORAL_DEEP, bg=CREAM)
        self.msg.pack(pady=(2, 4))

        bar = tk.Frame(self.root, bg=CREAM)
        bar.pack(pady=(2, 0))
        self.ok_btn = tk.Button(bar, text=("打开 Tabbit" if self.mode == "unlock" else "设置并打开"),
                                command=self.submit, font=tk_face(12, True),
                                bg=CORAL, fg=WHITE, activebackground=CORAL_DEEP, activeforeground=WHITE,
                                relief="flat", bd=0, padx=22, pady=7, cursor="hand2")
        self.ok_btn.pack(side="left", padx=(0, 12))
        self.cancel_btn = tk.Button(bar, text="取消", command=lambda: self.close("cancel"),
                                    font=tk_face(11), bg=SAND, fg=INK_SOFT, activebackground=CORAL_SOFT,
                                    relief="flat", bd=0, padx=18, pady=7, cursor="hand2")
        self.cancel_btn.pack(side="left")

        tip = guard_note or ("密码只在本机校验，不联网、不记忆" if self.mode == "unlock"
                             else "忘记密码：删除 gate.dat 后重新设置")
        tk.Label(self.root, text=tip, font=tk_face(9), fg=MUTED, bg=CREAM).pack(side="bottom", pady=(0, 14))

        self.root.update_idletasks()
        w = self.root.winfo_width() or 440
        h = self.root.winfo_height() or 340
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        try:
            self.entries[0].focus_force()
        except Exception:
            pass

    def _activity(self, _event=None) -> None:
        self.last_activity = time.monotonic()

    # --------------------------------------------------------------- 状态机
    def submit(self) -> None:
        if self._closed or self.gate.cooling(time.monotonic()):
            return
        now = time.monotonic()
        texts = [e.get() for e in self.entries]
        if self.mode == "setup":
            self._submit_setup(texts, now)
            return
        status = self.gate.submit(texts[0], now)
        self._clear()
        if status == "ok":
            self.finish_ok()
        elif status == "empty":
            self.message_var.set("请输入密码")
        elif status == "cooldown":
            self._enter_cooldown("请稍后再试")
        else:
            self.message_var.set("再试一次")

    def _submit_setup(self, texts: list[str], now: float) -> None:
        if not texts[0].strip():
            self.message_var.set("请输入密码")
            return
        if texts[0] != texts[1]:
            self._clear()
            self.message_var.set("两次不一致，再试一次")
            return
        try:
            info = self.save(texts[0]) if self.save else {}
        except gate_store.GateError as exc:
            self.message_var.set(f"写入失败：{exc}")
            return
        self.acl = info
        self._clear()
        self.finish_ok()

    def _clear(self) -> None:
        for e in self.entries:
            e.delete(0, tk.END)
        try:
            self.entries[0].focus_set()
        except Exception:
            pass

    def _enter_cooldown(self, text: str) -> None:
        self.message_var.set(text)
        self._set_enabled(False)

    def _set_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for e in self.entries:
            e.configure(state=state)
        self.ok_btn.configure(state=state)
        if enabled:
            try:
                self.entries[0].focus_set()
            except Exception:
                pass

    # ------------------------------------------------------------------ 收尾
    def finish_ok(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.result = {"result": "ok", "mode": self.mode, "acl": getattr(self, "acl", None)}
        self._destroy()

    def close(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self.result = {"result": "cancel", "reason": reason, "mode": self.mode}
        self._destroy()

    def _destroy(self) -> None:
        try:
            self.root.quit()
        except Exception:
            pass

    # ------------------------------------------------------------------ 心跳
    def _tick(self) -> None:
        if self._closed:
            return
        now = time.monotonic()
        self._drain_commands(now)
        if self._closed:
            return
        if self.gate.state.cooldown_until and not self.gate.cooling(now):
            # 冷却结束：输入恢复，失败计数归零（不显示剩余次数）
            self.message_var.set("再试一次")
            self._set_enabled(True)
        elif self.gate.cooling(now):
            left = int(self.gate.remaining(now) + 0.999)
            self.message_var.set(f"请稍后再试（{left} 秒）")
        if idle_timed_out(self.last_activity, now, self.idle_sec):
            self.close("idle_timeout")
            return
        self.root.after(120, self._tick)

    # -------------------------------------------------------- 验收控制通道
    def _drain_commands(self, now: float) -> None:
        while True:
            try:
                item = self.commands.get_nowait()
            except queue.Empty:
                return
            if isinstance(item, tuple):
                cmd, box = item
            else:  # 兼容直接塞 dict 的调试用法
                cmd, box = item, {}
            cmd = cmd or {}
            name = str(cmd.get("cmd", ""))
            try:
                if name == "auth_status":
                    box.update({
                        "mode": self.mode, "message": self.message_var.get(),
                        "cooling": self.gate.cooling(now),
                        "cooldown_remaining": round(self.gate.remaining(now), 1),
                        "fails": self.gate.state.fails,
                        "done": self._closed, "result": self.result,
                    })
                elif name == "auth_input":
                    idx = int(cmd.get("field", 1)) - 1
                    if 0 <= idx < len(self.entries):
                        self.entries[idx].delete(0, tk.END)
                        self.entries[idx].insert(0, str(cmd.get("text") or ""))
                    self._activity()
                elif name == "auth_submit":
                    self._activity()
                    self.submit()
                elif name == "auth_cancel":
                    self.close("cancel")
                    box.update({"ok": True})
                    return
                elif name == "auth_esc":
                    self.close("esc")
                    box.update({"ok": True})
                    return
                elif name == "auth_close":
                    self.close("close")
                    box.update({"ok": True})
                    return
                else:
                    box.update({"error": f"unknown:{name}"})
            except Exception as exc:
                box.update({"error": f"{type(exc).__name__}: {exc}"})
            box.update({"ok": True})


THEME_LABELS = {"cream": "奶油（默认）", "night": "夜间", "sticker": "贴纸"}


class SettingsWindow:
    """设置窗：基础节奏、计时口径、主题与界面背景。

    保存时把改动合并进 config.json，并（若守门员在跑）发 reload_config 立即生效。
    可由入口选择窗右上角、托盘菜单打开；主窗口被隐藏（托盘驻留）时也能独立显示。
    """

    def __init__(self, master, *, config_path=None, data_dir=None, on_close=None) -> None:
        from pathlib import Path

        from .config import load_config

        self._Path = Path
        self.data_dir = Path(data_dir) if data_dir else Path(__file__).resolve().parent.parent / "data"
        self.config_path = Path(config_path) if config_path else self.data_dir / "config.json"
        self.cfg = load_config(self.config_path)
        self.on_close = on_close
        self.pending_bg: str | None = None     # None=保持不变；""=恢复默认
        self.saved = False

        self.win = tk.Toplevel(master)
        self.win.title("Tabbit Guard · 设置")
        self.win.configure(bg=CREAM)
        self.win.resizable(False, False)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda _e: self.close())
        self._build()
        self.win.update_idletasks()
        w, h = 620, max(520, self.win.winfo_reqheight())
        try:
            viewable = bool(master.winfo_viewable())
        except tk.TclError:
            viewable = False
        if viewable:
            x = master.winfo_rootx() + max(0, (master.winfo_width() - w) // 2)
            y = master.winfo_rooty() + max(0, (master.winfo_height() - h) // 3)
        else:
            # 守门员以 --hidden 驻留时 root 是隐藏的：居中到屏幕，别挤在左上角
            x = max(0, (self.win.winfo_screenwidth() - w) // 2)
            y = max(0, (self.win.winfo_screenheight() - h) // 3)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        try:
            if viewable:
                self.win.transient(master)
            self.win.grab_set()
            self.win.focus_force()
        except tk.TclError:
            pass

    # ---- 小工具
    def _section(self, title: str) -> tk.Frame:
        wrap = tk.Frame(self.win, bg=CREAM)
        wrap.pack(fill="x", padx=26, pady=(14, 0))
        tk.Label(wrap, text=title, bg=CREAM, fg=INK, font=tk_face(12, True)).pack(anchor="w")
        body = tk.Frame(wrap, bg=CREAM)
        body.pack(fill="x", pady=(6, 0))
        return body

    def _num_row(self, body, label: str, var, lo: int, hi: int, unit: str = "分钟") -> None:
        row = tk.Frame(body, bg=CREAM)
        row.pack(fill="x", pady=3)
        tk.Label(row, text=label, bg=CREAM, fg=INK_SOFT, font=tk_face(10), width=18,
                 anchor="w").pack(side="left")
        tk.Spinbox(row, from_=lo, to=hi, increment=1, width=7, textvariable=var,
                   font=tk_face(11), relief="solid", bd=1, bg=WHITE,
                   buttonbackground=SAND).pack(side="left")
        tk.Label(row, text=unit, bg=CREAM, fg=MUTED, font=tk_face(9)).pack(side="left", padx=6)

    # ---- 界面
    def _build(self) -> None:
        tk.Label(self.win, text="设置", bg=CREAM, fg=INK, font=tk_face(18, True)).pack(anchor="w", padx=26, pady=(18, 0))
        tk.Label(self.win, text="改完点保存即可，不用重启程序。", bg=CREAM, fg=MUTED,
                 font=tk_face(9)).pack(anchor="w", padx=26)

        body = self._section("节奏")
        self.var_interval = tk.StringVar(value=f"{self.cfg.interval_min:g}")
        self.var_lock = tk.StringVar(value=f"{self.cfg.lock_min:g}")
        self.var_mini = tk.StringVar(value=f"{self.cfg.mini_rest_sec:g}")
        self.var_extend = tk.StringVar(value=f"{self.cfg.cycle_extend_min:g}")
        self._num_row(body, "单次观看时长", self.var_interval, 5, 720)
        self._num_row(body, "休息间隔（强制）", self.var_lock, 1, 120)
        self._num_row(body, "看完先强制休息", self.var_mini, 5, 300, "秒")
        self._num_row(body, "“继续看”额度", self.var_extend, 1, 60)

        body2 = self._section("计时口径")
        self.var_minimized = tk.BooleanVar(value=bool(self.cfg.count_when_minimized))
        self.var_unfocused = tk.BooleanVar(value=bool(self.cfg.count_when_unfocused))
        for text, var in (("浏览器最小化时继续计时", self.var_minimized),
                          ("浏览器被遮挡（不在前台）时继续计时", self.var_unfocused)):
            tk.Checkbutton(body2, text=text, variable=var, bg=CREAM, fg=INK,
                           activebackground=CREAM, font=tk_face(10), selectcolor=WHITE,
                           highlightthickness=0, bd=0).pack(anchor="w")

        body3 = self._section("外观 / 界面背景")
        row = tk.Frame(body3, bg=CREAM)
        row.pack(fill="x", pady=3)
        tk.Label(row, text="主题", bg=CREAM, fg=INK_SOFT, font=tk_face(10), width=18,
                 anchor="w").pack(side="left")
        self.var_theme = tk.StringVar(value=self.cfg.theme if self.cfg.theme in THEME_LABELS else "cream")
        tk.OptionMenu(row, self.var_theme, *THEME_LABELS.keys()).configure(
            font=tk_face(10), bg=WHITE, relief="solid", bd=1, highlightthickness=0)
        row.winfo_children()[-1].pack(side="left")
        self.lbl_theme = tk.Label(row, text="", bg=CREAM, fg=MUTED, font=tk_face(9))
        self.lbl_theme.pack(side="left", padx=8)
        self.var_theme.trace_add("write", lambda *_: self.lbl_theme.configure(
            text=THEME_LABELS.get(self.var_theme.get(), "")))

        row2 = tk.Frame(body3, bg=CREAM)
        row2.pack(fill="x", pady=(6, 0))
        tk.Label(row2, text="背景图片", bg=CREAM, fg=INK_SOFT, font=tk_face(10), width=18,
                 anchor="w").pack(side="left")
        self.lbl_bg = tk.Label(row2, text="", bg=CREAM, fg=MUTED, font=tk_face(9),
                               anchor="w", width=25)
        self.lbl_bg.pack(side="left")
        for text, fn, w in (("选择图片…", self._pick_bg, 10), ("恢复默认", self._reset_bg, 8)):
            tk.Button(row2, text=text, command=fn, bg=WHITE, fg=INK, font=tk_face(9),
                      relief="solid", bd=1, padx=8, pady=3, width=w,
                      cursor="hand2").pack(side="left", padx=4)

        row3 = tk.Frame(body3, bg=CREAM)
        row3.pack(fill="x", pady=(6, 0))
        tk.Label(row3, text="背景模糊（0–12）", bg=CREAM, fg=INK_SOFT, font=tk_face(10),
                 width=18, anchor="w").pack(side="left")
        self.var_blur = tk.DoubleVar(value=float(self.cfg.background_blur))
        tk.Scale(row3, from_=0, to=12, resolution=0.5, orient="horizontal", length=220,
                 variable=self.var_blur, bg=CREAM, fg=INK, font=tk_face(9),
                 highlightthickness=0, troughcolor=SAND, showvalue=True).pack(side="left")

        body4 = self._section("其他")
        from . import autostart

        self.var_autostart = tk.BooleanVar(value=bool(autostart.is_enabled()))
        self.var_sound = tk.BooleanVar(value=bool(self.cfg.sound_enabled))
        tk.Checkbutton(body4, text="开机自动启动（随 Windows 登录在后台运行，不需要管理员）",
                       variable=self.var_autostart, bg=CREAM, fg=INK, activebackground=CREAM,
                       font=tk_face(10), selectcolor=WHITE, highlightthickness=0,
                       bd=0).pack(anchor="w")
        row_snd = tk.Frame(body4, bg=CREAM)
        row_snd.pack(fill="x", pady=(4, 0))
        tk.Checkbutton(row_snd, text="提示音（打断开始 / 冷静结束 / 休息结束）",
                       variable=self.var_sound, bg=CREAM, fg=INK, activebackground=CREAM,
                       font=tk_face(10), selectcolor=WHITE, highlightthickness=0,
                       bd=0).pack(side="left")
        tk.Button(row_snd, text="试听", command=self._preview_sound, bg=WHITE, fg=INK,
                  font=tk_face(9), relief="solid", bd=1, padx=8, pady=2,
                  cursor="hand2").pack(side="left", padx=10)

        foot = tk.Frame(self.win, bg=CREAM)
        foot.pack(fill="x", padx=26, pady=(16, 16))
        tk.Button(foot, text="保存设置", command=self.save, bg=CORAL, fg=WHITE,
                  activebackground=CORAL_DEEP, activeforeground=WHITE, relief="flat", bd=0,
                  font=tk_face(12, True), padx=20, pady=8, cursor="hand2").pack(side="left")
        tk.Button(foot, text="取消", command=self.close, bg=CREAM, fg=MUTED, relief="flat", bd=0,
                  font=tk_face(10), cursor="hand2").pack(side="left", padx=10)
        self.lbl_msg = tk.Label(foot, text="", bg=CREAM, fg=CORAL_DEEP, font=tk_face(10))
        self.lbl_msg.pack(side="left", padx=8)
        self._refresh_bg_label()

    def _refresh_bg_label(self) -> None:
        if self.pending_bg is not None:
            path = self.pending_bg
        else:
            path = self.cfg.background_image
        self.lbl_bg.configure(text=(self._Path(path).name if path else "（默认奶油底）"))

    def _pick_bg(self) -> None:
        from tkinter import filedialog

        path = filedialog.askopenfilename(
            parent=self.win, title="选择界面背景图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.bmp"), ("所有文件", "*.*")])
        if not path:
            return
        self.pending_bg = path
        self._refresh_bg_label()

    def _reset_bg(self) -> None:
        self.pending_bg = ""
        self._refresh_bg_label()

    def _preview_sound(self) -> None:
        try:
            from .notify import play_alert_sound

            play_alert_sound()
        except Exception:
            pass

    def save(self) -> None:
        from .config import update_config

        def _num(var, lo, hi, label):
            try:
                value = float(str(var.get()).strip())
            except Exception:
                raise ValueError(f"{label}要填数字")
            if not (lo <= value <= hi):
                raise ValueError(f"{label}必须在 {lo}–{hi} 之间")
            return value

        try:
            interval = _num(self.var_interval, 5, 720, "单次观看时长")
            lock = _num(self.var_lock, 1, 120, "休息间隔")
            mini = _num(self.var_mini, 5, 300, "看完先强制休息")
            extend = _num(self.var_extend, 1, 60, "“继续看”额度")
            # 自启是系统状态，先落地；写不进去就别静默吞掉，直接提示并留在设置窗
            from . import autostart

            want_auto = bool(self.var_autostart.get())
            if want_auto != autostart.is_enabled() and not autostart.set_enabled(want_auto):
                raise ValueError("开机自启写入失败（可能被系统策略限制）")
            changes = {
                "interval_min": interval,
                "lock_min": lock,
                "mini_rest_sec": mini,
                "cycle_extend_min": extend,
                "theme": self.var_theme.get(),
                "background_blur": float(self.var_blur.get()),
                "count_when_minimized": bool(self.var_minimized.get()),
                "count_when_unfocused": bool(self.var_unfocused.get()),
                "sound_enabled": bool(self.var_sound.get()),
            }
            if self.pending_bg is not None:
                if self.pending_bg:
                    import shutil
                    from pathlib import Path as _P

                    ext = _P(self.pending_bg).suffix.lower() or ".png"
                    dest = self.data_dir / f"background{ext}"
                    self.data_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(self.pending_bg, dest)
                    changes["background_image"] = str(dest)
                else:
                    changes["background_image"] = ""
            self.cfg = update_config(self.config_path, **changes)
        except Exception as exc:
            self.lbl_msg.configure(text=str(exc))
            return

        # 守门员在跑就叫它立刻重载配置（失败不影响已写盘的值）
        try:
            from .ipc import send_command

            send_command(self.data_dir, {"cmd": "reload_config"}, timeout=0.8)
        except Exception:
            pass
        try:
            from .store import Store

            Store(self.data_dir).log("settings_saved", interval_min=self.cfg.interval_min,
                                     lock_min=self.cfg.lock_min, mini_rest_sec=self.cfg.mini_rest_sec,
                                     theme=self.cfg.theme, background=bool(self.cfg.background_image),
                                     sound=bool(self.cfg.sound_enabled),
                                     autostart=bool(autostart.is_enabled()))
        except Exception:
            pass
        self.saved = True
        self.close()

    def close(self) -> None:
        try:
            self.win.grab_release()
        except tk.TclError:
            pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        if self.on_close:
            try:
                self.on_close(self.saved)
            except Exception:
                pass


def run_settings(*, config_path=None, data_dir=None) -> dict:
    """独立运行的设置窗（托盘/测试用）；返回 {result:"saved"|"cancel"}。"""
    from .winutil import enable_dpi_awareness

    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    state = {"saved": False}
    win = None
    try:
        win = SettingsWindow(root, config_path=config_path, data_dir=data_dir,
                             on_close=lambda saved: state.update(saved=saved))
        root.mainloop()
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return {"result": "saved" if state["saved"] else "cancel",
            "interval_min": getattr(win, "cfg", None).interval_min if win and state["saved"] else None}


def pick_presets(interval_min: float = 30.0) -> tuple[int, ...]:
    """选择窗的快捷时长：设置里的“单次观看时长”+ 固定 1 小时（去重，至少两项）。

    这样在设置里改“单次观看时长”后，每次入口/休息结束的选择窗第一项就是它。
    """
    try:
        base = int(round(float(interval_min)))
    except (TypeError, ValueError):
        base = 30
    base = max(5, min(base, 720))
    out = list(dict.fromkeys([base, 60]))
    if len(out) < 2:
        out.append(30 if base != 30 else 120)
    return tuple(out[:2])


class PickWindow:
    """入口时间选择窗：30 分钟 / 1 小时 / 自定义（分钟）。不含任何密码输入。"""

    PRESETS = (30, 60)

    def __init__(self, root: tk.Misc, *, commands=None, note: str = "",
                 presets=None, on_done=None) -> None:
        self.root = root
        self.commands: "queue.Queue[dict]" = commands or queue.Queue()
        self.presets = tuple(presets or self.PRESETS)
        self.result: dict | None = None
        self.message = ""
        self.on_done = on_done
        self._done = False
        self._build(note)
        self.root.after(80, self._poll)

    def _build(self, note: str) -> None:
        self.root.title("Tabbit Guard · 这次准备看多久？")
        self.root.configure(bg=CREAM)
        self.root.resizable(False, False)
        self.root.geometry("480x360")
        self.root.attributes("-topmost", False)
        self.root.protocol("WM_DELETE_WINDOW", lambda: self.close("close"))
        self.root.bind("<Escape>", lambda _e: self.close("esc"))

        top = tk.Frame(self.root, bg=CREAM)
        top.pack(fill="x", padx=30, pady=(14, 0))
        tk.Label(top, text="Tabbit Guard", bg=CREAM, fg=MUTED, font=tk_face(10)).pack(side="left")
        tk.Button(top, text="⚙ 设置", command=self.open_settings, bg=CREAM, fg=INK_SOFT,
                  activebackground=SAND, activeforeground=INK, relief="flat", bd=0,
                  font=tk_face(10), cursor="hand2", padx=8).pack(side="right")

        head = tk.Frame(self.root, bg=CREAM)
        head.pack(fill="x", padx=30, pady=(8, 4))
        tk.Label(head, text="这次准备看多久？", bg=CREAM, fg=INK,
                 font=tk_face(19, True)).pack(anchor="w")
        tk.Label(head, text="选一个时长开始计时；到点会先强制休息 30 秒。",
                 bg=CREAM, fg=MUTED, font=tk_face(10)).pack(anchor="w", pady=(4, 0))

        row = tk.Frame(self.root, bg=CREAM)
        row.pack(fill="x", padx=30, pady=(16, 6))
        for minutes in self.presets:
            label = "1 小时" if minutes == 60 else f"{minutes} 分钟"
            tk.Button(row, text=label, command=lambda m=minutes: self.choose(m),
                      bg=CORAL, fg=WHITE, activebackground=CORAL_DEEP, activeforeground=WHITE,
                      relief="flat", bd=0, font=tk_face(13, True), cursor="hand2",
                      width=10, pady=10).pack(side="left", padx=(0, 10))

        cus = tk.Frame(self.root, bg=CREAM)
        cus.pack(fill="x", padx=30, pady=(6, 4))
        tk.Label(cus, text="自定义", bg=CREAM, fg=INK_SOFT,
                 font=tk_face(11)).pack(side="left")
        self.entry = tk.Entry(cus, width=6, font=tk_face(13), relief="flat", bd=0,
                              bg=WHITE, fg=INK, insertbackground=CORAL, justify="center")
        self.entry.pack(side="left", padx=8, ipady=6)
        self.entry.bind("<Return>", lambda _e: self.choose(self.entry.get()))
        tk.Label(cus, text="分钟（5–720）", bg=CREAM, fg=MUTED,
                 font=tk_face(10)).pack(side="left")
        tk.Button(cus, text="开始", command=lambda: self.choose(self.entry.get()),
                  bg=CORAL_SOFT, fg=INK, activebackground=CORAL, activeforeground=WHITE,
                  relief="flat", bd=0, font=tk_face(11, True), cursor="hand2",
                  padx=14, pady=4).pack(side="left", padx=8)

        self.msg = tk.Label(self.root, text="", bg=CREAM, fg=CORAL_DEEP, font=tk_face(10))
        self.msg.pack(anchor="w", padx=30)
        if note:
            tk.Label(self.root, text=note, bg=CREAM, fg=MUTED, font=tk_face(9),
                     wraplength=420, justify="left").pack(anchor="w", padx=30, pady=(8, 0))
        tk.Button(self.root, text="取消", command=lambda: self.close("cancel"),
                  bg=CREAM, fg=MUTED, activebackground=CREAM, activeforeground=INK,
                  relief="flat", bd=0, font=tk_face(10), cursor="hand2").pack(anchor="e", padx=26, pady=(6, 12))

    def open_settings(self) -> None:
        """界面右上角的“⚙ 设置”：改节奏/计时口径/主题/背景，保存后立即生效。"""
        try:
            from .paths import data_dir

            d = data_dir()
            SettingsWindow(self.root, config_path=d / "config.json", data_dir=d)
        except Exception as exc:
            self.msg.configure(text=f"设置打开失败：{type(exc).__name__}")

    def choose(self, minutes) -> None:
        try:
            value = int(str(minutes).strip())
        except Exception:
            self.msg.configure(text="请输入 5–720 之间的整数分钟")
            return
        if value < 5 or value > 720:
            self.msg.configure(text="请输入 5–720 之间的整数分钟")
            return
        self.result = {"result": "ok", "minutes": value}
        self._close_window()

    def close(self, reason: str) -> None:
        self.result = {"result": "cancel", "reason": reason}
        self._close_window()

    def _close_window(self) -> None:
        try:
            self.root.destroy()
        except Exception:
            pass
        if not self._done:
            self._done = True
            if self.on_done:
                try:
                    self.on_done(dict(self.result or {"result": "cancel", "reason": "destroyed"}))
                except Exception:
                    pass

    def _poll(self) -> None:
        try:
            while True:
                cmd, box = self.commands.get_nowait()
                name = str(cmd.get("cmd") or "")
                if name in ("pick", "pick_minutes"):
                    self.choose(cmd.get("minutes") or 0)
                    box.update({"ok": True})
                elif name in ("close", "cancel"):
                    self.close("remote")
                    box.update({"ok": True})
                else:
                    box.update({"error": f"unknown:{name}"})
        except queue.Empty:
            pass
        except Exception as exc:
            self.msg.configure(text=f"{type(exc).__name__}: {exc}")
        if self.result is None:
            try:
                self.root.after(80, self._poll)
            except Exception:
                pass


def run_pick_minutes(*, commands=None, note: str = "", presets=None, on_window=None) -> dict:
    """入口先问“这次看多久”，返回 {result:"ok", minutes:N} 或 {result:"cancel"}。"""
    from .winutil import enable_dpi_awareness

    enable_dpi_awareness()
    root = tk.Tk()
    win: PickWindow | None = None
    try:
        root.withdraw()
        try:
            from .ui import icons

            icons.apply_window_icon(root)
        except Exception:
            pass
        win = PickWindow(root, commands=commands, note=note, presets=presets)
        if on_window:
            on_window(win)
        root.deiconify()
        root.mainloop()
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return (win.result if win and win.result else {"result": "cancel", "reason": "destroyed"})


def run_auth(*, mode: str, verify, save=None, commands=None, idle_sec: float | None = None,
             cooldown_sec: float | None = None, guard_note: str = "", on_window=None) -> dict:
    """建一个小 Tk 根窗口跑密码流程，返回 {result, reason?}；不残留任何窗口。"""
    from .winutil import enable_dpi_awareness

    enable_dpi_awareness()
    root = tk.Tk()
    win: AuthWindow | None = None
    try:
        root.withdraw()
        try:
            from .ui import icons

            icons.apply_window_icon(root)
        except Exception:
            pass
        win = AuthWindow(root, mode=mode, verify=verify, save=save, commands=commands,
                         idle_sec=idle_sec, cooldown_sec=cooldown_sec, guard_note=guard_note)
        if on_window:
            on_window(win)
        root.deiconify()
        root.mainloop()
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return (win.result if win and win.result else {"result": "cancel", "reason": "destroyed"})
