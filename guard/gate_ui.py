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
        # 测试阶段不置顶：密码窗只做普通窗口，靠 lift + 键盘焦点，不压在其他程序之上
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
