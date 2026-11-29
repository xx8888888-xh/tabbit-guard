"""控制面板：今日汇总 + 实时探针 + 设置 + 背景自定义。"""
from __future__ import annotations

import shutil
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from PIL import ImageTk

from ..config import Config, save_config
from ..store import human_duration, mmss
from . import art, theme as T

BG = "#FFF8F1"
CARD = "#FFFDFB"
INK = "#%02X%02X%02X" % T.INK
INK_SOFT = "#%02X%02X%02X" % T.INK_SOFT
MUTED = "#%02X%02X%02X" % T.MUTED
FAINT = "#%02X%02X%02X" % T.FAINT
CORAL = "#%02X%02X%02X" % T.CORAL
CORAL_DEEP = "#%02X%02X%02X" % T.CORAL_DEEP
FONT = ("Microsoft YaHei UI", 10)
FONT_S = ("Microsoft YaHei UI", 9)
FONT_NUM = ("Microsoft YaHei UI", 19, "bold")


class Panel:
    def __init__(self, root: tk.Misc, app) -> None:
        self.app = app
        self.root = tk.Toplevel(root)
        self.root.title("Tabbit Guard · 控制面板")
        self.root.configure(bg=BG)
        w, h = 900, 780
        self.root.geometry(f"{w}x{h}+{max(0, (root.winfo_screenwidth() - w) // 2)}+80")
        self.root.minsize(820, 720)
        self.root.protocol("WM_DELETE_WINDOW", self.close_panel)  # 关闭面板≠退出程序
        self.root.bind("<Map>", self._on_map)  # 从任务栏恢复时把标题改回来
        self._header_photo = None
        self._close_dlg = None
        self._build()
        app.on_state_change = self.refresh

    # ------------------------------------------------------------------ 构建
    def _build(self) -> None:
        header = tk.Canvas(self.root, width=900, height=150, highlightthickness=0, bd=0, bg=BG)
        header.pack(fill="x")
        self._header_photo = ImageTk.PhotoImage(self._render_header(900, 150))
        header.create_image(0, 0, anchor="nw", image=self._header_photo)

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=26, pady=(14, 18))

        # 实时状态
        self.lbl_status = tk.Label(body, text="正在启动…", bg=BG, fg=INK_SOFT, font=FONT, anchor="w", justify="left")
        self.lbl_status.pack(fill="x")
        self.lbl_next = tk.Label(body, text="", bg=BG, fg=MUTED, font=FONT_S, anchor="w")
        self.lbl_next.pack(fill="x", pady=(2, 2))
        self.lbl_selfcheck = tk.Label(body, text="自检：未运行", bg=BG, fg=MUTED, font=FONT_S,
                                      anchor="w", justify="left", wraplength=820)
        self.lbl_selfcheck.pack(fill="x", pady=(0, 2))
        self.lbl_export = tk.Label(body, text="", bg=BG, fg=MUTED, font=FONT_S,
                                   anchor="w", justify="left", wraplength=820)
        self.lbl_export.pack(fill="x", pady=(0, 12))

        # 今日统计
        stats = tk.Frame(body, bg=CARD, highlightbackground="#F0DED2", highlightthickness=1)
        stats.pack(fill="x")
        self.stat_labels = {}
        for i, (key, title) in enumerate((("watched", "今天累计看"), ("interrupts", "被打断"), ("extends", "延长次数"))):
            col = tk.Frame(stats, bg=CARD)
            col.pack(side="left", expand=True, fill="x", pady=14)
            tk.Label(col, text=title, bg=CARD, fg=MUTED, font=FONT_S).pack()
            v = tk.Label(col, text="—", bg=CARD, fg=INK, font=FONT_NUM)
            v.pack()
            self.stat_labels[key] = v

        # 设置
        box = tk.LabelFrame(body, text=" 节奏设置 ", bg=BG, fg=INK_SOFT, font=FONT_S, bd=1, relief="solid", labelanchor="nw")
        box.pack(fill="x", pady=(16, 0))

        row1 = tk.Frame(box, bg=BG)
        row1.pack(fill="x", padx=12, pady=(8, 4))
        tk.Label(row1, text="单次观看时长（分钟）", bg=BG, fg=INK, font=FONT).pack(side="left")
        self.var_interval = tk.StringVar(value=str(self.app.cfg.interval_min))
        tk.Spinbox(row1, from_=1, to=600, increment=1, width=7, textvariable=self.var_interval).pack(side="left", padx=(8, 24))
        tk.Label(row1, text="应急缓冲（分钟）", bg=BG, fg=INK, font=FONT).pack(side="left")
        self.var_grace = tk.StringVar(value=str(self.app.cfg.grace_min))
        tk.Spinbox(row1, from_=1, to=60, increment=1, width=7, textvariable=self.var_grace).pack(side="left", padx=8)

        row1b = tk.Frame(box, bg=BG)
        row1b.pack(fill="x", padx=12, pady=(0, 4))
        tk.Label(row1b, text="休息间隔（分钟）", bg=BG, fg=INK, font=FONT).pack(side="left")
        self.var_lock = tk.StringVar(value=str(self.app.cfg.lock_min))
        tk.Spinbox(row1b, from_=1, to=120, increment=1, width=7, textvariable=self.var_lock).pack(side="left", padx=(8, 24))
        tk.Label(row1b, text="看完先冷静（秒）", bg=BG, fg=INK, font=FONT).pack(side="left")
        self.var_mini = tk.StringVar(value=str(self.app.cfg.mini_rest_sec))
        tk.Spinbox(row1b, from_=5, to=300, increment=5, width=7, textvariable=self.var_mini).pack(side="left", padx=8)

        row2 = tk.Frame(box, bg=BG)
        row2.pack(fill="x", padx=12, pady=4)
        # 两个开关各管一件事，文案必须与 detect.py 的实际判据一一对应：
        # var_minimized → count_when_minimized（窗口最小化），
        # var_unfocused → count_when_unfocused（窗口被别的程序挡住/切到后台）。
        self.var_minimized = tk.BooleanVar(value=self.app.cfg.count_when_minimized)
        tk.Checkbutton(row2, text="浏览器最小化时继续计时", variable=self.var_minimized,
                       bg=BG, fg=INK, activebackground=BG, font=FONT, selectcolor=CARD,
                       highlightthickness=0, bd=0).pack(side="left")
        self.var_unfocused = tk.BooleanVar(value=self.app.cfg.count_when_unfocused)
        tk.Checkbutton(row2, text="浏览器被遮挡（不在前台）时继续计时", variable=self.var_unfocused,
                       bg=BG, fg=INK, activebackground=BG, font=FONT, selectcolor=CARD,
                       highlightthickness=0, bd=0).pack(side="left", padx=(18, 0))

        row3 = tk.Frame(box, bg=BG)
        row3.pack(fill="x", padx=12, pady=(4, 2))
        tk.Label(row3, text="检测进程名（逗号分隔）", bg=BG, fg=INK, font=FONT).pack(side="left")
        self.var_procs = tk.StringVar(value=", ".join(self.app.cfg.process_names))
        tk.Entry(row3, textvariable=self.var_procs, width=42, font=FONT_S, bg=CARD, relief="solid", bd=1).pack(side="left", padx=8)

        row3b = tk.Frame(box, bg=BG)
        row3b.pack(fill="x", padx=12, pady=(2, 2))
        # 全屏提醒旁路：静音 Toast 一定发（只求留痕），提示音按这个开关决定响不响
        self.var_fs_beep = tk.BooleanVar(value=bool(self.app.cfg.fullscreen_beep))
        tk.Checkbutton(row3b, text="全屏压住提醒时播一声提示音（静音 Toast 仍会留痕）",
                       variable=self.var_fs_beep, bg=BG, fg=INK, activebackground=BG,
                       font=FONT, selectcolor=CARD, highlightthickness=0, bd=0).pack(side="left")

        row3c = tk.Frame(box, bg=BG)
        row3c.pack(fill="x", padx=12, pady=(2, 2))
        self.var_sound = tk.BooleanVar(value=bool(self.app.cfg.sound_enabled))
        tk.Checkbutton(row3c, text="提示音（打断开始 / 冷静结束 / 休息结束）",
                       variable=self.var_sound, bg=BG, fg=INK, activebackground=BG,
                       font=FONT, selectcolor=CARD, highlightthickness=0, bd=0).pack(side="left")

        row4 = tk.Frame(box, bg=BG)
        row4.pack(fill="x", padx=12, pady=(6, 12))
        tk.Button(row4, text="保存设置", command=self._save, bg=CORAL, fg="white", font=FONT,
                  activebackground=CORAL_DEEP, activeforeground="white", relief="flat", padx=18, pady=6,
                  cursor="hand2").pack(side="left")
        tk.Button(row4, text="显示/隐藏状态窗", command=self.app.toggle_status_window,
                  bg=CARD, fg=INK, font=FONT_S, relief="solid", bd=1, padx=12, pady=4,
                  cursor="hand2").pack(side="left", padx=10)
        self.lbl_saved = tk.Label(row4, text="", bg=BG, fg=MUTED, font=FONT_S)
        self.lbl_saved.pack(side="left", padx=10)

        # 背景
        box2 = tk.LabelFrame(body, text=" 打断画面背景 ", bg=BG, fg=INK_SOFT, font=FONT_S, bd=1, relief="solid", labelanchor="nw")
        box2.pack(fill="x", pady=(14, 0))
        rowb = tk.Frame(box2, bg=BG)
        rowb.pack(fill="x", padx=12, pady=12)
        self.lbl_bg = tk.Label(rowb, text="", bg=BG, fg=INK_SOFT, font=FONT_S, anchor="w")
        self.lbl_bg.pack(side="left", fill="x", expand=True)
        tk.Button(rowb, text="选择本地图片", command=self._pick_bg, bg=CARD, fg=INK, font=FONT_S,
                  relief="solid", bd=1, padx=12, pady=4, cursor="hand2").pack(side="left", padx=6)
        tk.Button(rowb, text="恢复默认", command=self._reset_bg, bg=CARD, fg=INK, font=FONT_S,
                  relief="solid", bd=1, padx=12, pady=4, cursor="hand2").pack(side="left")

        rowb2 = tk.Frame(box2, bg=BG)
        rowb2.pack(fill="x", padx=12, pady=(0, 12))
        tk.Label(rowb2, text="背景暗化/模糊（0–12）", bg=BG, fg=INK, font=FONT).pack(side="left")
        self.var_blur = tk.DoubleVar(value=float(self.app.cfg.background_blur))
        scale = tk.Scale(rowb2, from_=0, to=12, resolution=0.5, orient="horizontal", length=240,
                         variable=self.var_blur, bg=BG, fg=INK, font=FONT_S, highlightthickness=0,
                         troughcolor=CARD, showvalue=True)
        scale.pack(side="left", padx=(10, 6))
        tk.Button(rowb2, text="应用", command=self._save_blur, bg=CARD, fg=INK, font=FONT_S,
                  relief="solid", bd=1, padx=12, pady=4, cursor="hand2").pack(side="left")

        # 底部
        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x", pady=(16, 0))
        tk.Label(foot, text=f"数据目录：{self.app.store.dir}", bg=BG, fg=FAINT, font=FONT_S).pack(side="left")
        tk.Button(foot, text="退出程序（需回答 3 个问题）", command=lambda: self.app.request_quit("panel"),
                  bg=CARD, fg=CORAL_DEEP, font=FONT_S, relief="solid", bd=1, padx=12, pady=4,
                  cursor="hand2").pack(side="right")
        tk.Button(foot, text="导出诊断包…", command=lambda: self.app.export_diagnostics(),
                  bg=CARD, fg=INK_SOFT, font=FONT_S, relief="solid", bd=1, padx=12, pady=4,
                  cursor="hand2").pack(side="right", padx=(0, 8))

    def _render_header(self, w: int, h: int):
        img = art.build_backdrop((w, h))
        k = art.scale_k(w, h)
        T.draw_text(img, (34, 40), "Tabbit Guard", int(34 * max(1.0, k)), fill=T.INK, anchor="la")
        T.draw_text(img, (36, 92), "看 Tabbit 的时候，也别忘了学习呀～", int(16 * max(1.0, k)), fill=T.INK_SOFT, anchor="la")
        T.paste_center(img, art.clock_badge(64), (w - 70, 70))
        return img.convert("RGB")

    # ------------------------------------------------------------------ 交互
    def show(self) -> None:
        try:
            self.root.title("Tabbit Guard · 控制面板")
        except tk.TclError:
            pass
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_map(self, _event=None) -> None:
        """从任务栏按钮恢复（deiconify/map）时，把“仍在守护中”的标题改回正常标题。"""
        try:
            self.root.title("Tabbit Guard · 控制面板")
        except tk.TclError:
            pass

    def hide(self) -> None:
        self.root.withdraw()

    def close_panel(self) -> None:
        """点标题栏的 ×：先把“关闭”的含义摆明白，再执行。

        旧实现直接 withdraw：窗口没了、托盘图标又可能被 Win11 收进溢出区，
        用户以为程序退出了，后台却还在计时、并在看浏览器时最小化它。
        现在必须二选一 —— 最小化到后台（继续守护，任务栏按钮/托盘都写明状态、可一键找回）
        或真正退出（走三问的正常退出流程）。对话框的 ×/Esc = 留在面板。
        """
        if self._close_dlg is not None:
            try:
                self._close_dlg.lift()
                self._close_dlg.focus_force()
                return
            except tk.TclError:
                self._close_dlg = None
        self._open_close_dialog()

    def _open_close_dialog(self) -> None:
        st = self.app.status()
        m = st["machine"]
        lock_left = float(m.get("lock_left") or 0)
        state = str(m.get("state") or "")
        if lock_left > 0:
            status_text = f"现在正在禁止查看：还剩 {mmss(int(lock_left))}，浏览器会被继续最小化。"
        elif state == "INTERRUPT":
            status_text = "现在正有一条提醒等你选择；收起面板不会让它消失。"
        else:
            status_text = "守门员仍在后台计时；一旦开始看，到点就会拦截。"

        dlg = tk.Toplevel(self.root)
        self._close_dlg = dlg
        dlg.title("收起守门员？")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.protocol("WM_DELETE_WINDOW", self._close_dialog)  # × = 取消，留在面板

        wrap = tk.Frame(dlg, bg=BG, width=520)
        wrap.pack(fill="both", expand=True, padx=22, pady=18)
        tk.Label(wrap, text="关掉这个面板 ≠ 退出守门员", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 14, "bold"), anchor="w").pack(fill="x")
        tk.Label(wrap, text=status_text, bg=BG, fg=INK_SOFT, font=FONT,
                 anchor="w", justify="left", wraplength=460).pack(fill="x", pady=(8, 4))
        tk.Label(wrap, text="请选一个明确的做法：", bg=BG, fg=MUTED, font=FONT_S,
                 anchor="w").pack(fill="x", pady=(6, 10))

        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x")
        tk.Button(row, text="最小化（继续守护）", command=self._minimize_to_background,
                  bg=CORAL, fg="white", font=FONT, activebackground=CORAL_DEEP,
                  activeforeground="white", relief="flat", padx=16, pady=8,
                  cursor="hand2").pack(side="left")
        tk.Button(row, text="退出守门员（答 3 个问题）", command=self._quit_from_panel,
                  bg=CARD, fg=CORAL_DEEP, font=FONT_S, relief="solid", bd=1,
                  padx=12, pady=7, cursor="hand2").pack(side="left", padx=(10, 0))

        tk.Label(wrap, text="最小化后任务栏按钮会写着「仍在守护中」，点它就能回到这里；托盘图标也一直保留",
                 bg=BG, fg=FAINT, font=FONT_S, anchor="w").pack(fill="x", pady=(12, 0))
        tk.Button(wrap, text="留在面板（取消）", command=self._close_dialog,
                  bg=BG, fg=MUTED, font=FONT_S, relief="flat", bd=0,
                  cursor="hand2").pack(anchor="e", pady=(8, 0))

        dlg.bind("<Escape>", lambda _e: self._close_dialog())
        dlg.update_idletasks()
        w = max(520, dlg.winfo_reqwidth())
        h = max(240, dlg.winfo_reqheight())
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 3)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.grab_set()
        dlg.focus_force()

    def _close_dialog(self) -> None:
        dlg, self._close_dlg = self._close_dlg, None
        if dlg is not None:
            try:
                dlg.grab_release()
            except tk.TclError:
                pass
            try:
                dlg.destroy()
            except tk.TclError:
                pass

    def _flash_taskbar(self, times: int = 3) -> None:
        """让任务栏按钮闪几下：最小化以后，这是最不会漏看的“我还在”提示。"""
        try:
            import ctypes
            from ctypes import wintypes

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND),
                            ("dwFlags", wintypes.DWORD), ("uCount", wintypes.UINT),
                            ("dwTimeout", wintypes.DWORD)]

            hwnd = ctypes.windll.user32.GetAncestor(int(self.root.winfo_id()), 2)  # GA_ROOT
            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x00000003, int(times), 0)  # FLASHW_ALL
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception:
            pass

    def _minimize_to_background(self) -> None:
        """明确选择“继续守护”：最小化，而不是退出。

        用 iconify 而不是 withdraw：Win11 会把新托盘图标收进溢出区，
        窗口一消失就特别像“已经退出了”。留下任务栏按钮、并把标题写成
        “仍在守护中”，既能让状态一直可见，也能一键点回来。
        """
        self._close_dialog()
        try:
            self.root.title("Tabbit Guard · 仍在守护中")
        except tk.TclError:
            pass
        self.root.iconify()
        self._flash_taskbar(3)
        try:
            self.app.store.log("panel_minimize", mode="taskbar",
                               left=round(float(self.app.status()["machine"]["lock_left"]), 1))
        except Exception:
            pass
        if self.app.tray is not None:
            try:
                self.app.tray.set_title("Tabbit Guard · 仍在守护（后台计时/拦截中，双击看当前提醒）")
            except Exception:
                pass
        try:
            self.app._notify("Tabbit Guard 仍在守护",
                             "窗口只是最小化了，程序没有退出：后台继续计时，到点仍会拦截并最小化浏览器。"
                             "点任务栏上的「仍在守护中」，或右键托盘菜单，都能回来。")
        except Exception:
            pass

    def _quit_from_panel(self) -> None:
        self._close_dialog()
        self.app.request_quit("panel")

    def _save(self) -> None:
        try:
            cfg = Config(**self.app.cfg.to_dict())
            cfg.interval_min = float(self.var_interval.get())
            cfg.grace_min = float(self.var_grace.get())
            cfg.lock_min = float(self.var_lock.get())
            cfg.mini_rest_sec = float(self.var_mini.get())
            cfg.count_when_minimized = bool(self.var_minimized.get())
            cfg.count_when_unfocused = bool(self.var_unfocused.get())
            cfg.fullscreen_beep = bool(self.var_fs_beep.get())
            cfg.sound_enabled = bool(self.var_sound.get())
            cfg.process_names = [p.strip() for p in self.var_procs.get().split(",") if p.strip()]
            self.app.apply_config(cfg)
            self.lbl_saved.configure(text="已保存 ✓")
            self.root.after(2500, lambda: self.lbl_saved.configure(text=""))
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)

    def _pick_bg(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root, title="选择背景图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.bmp"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            ext = Path(path).suffix.lower() or ".png"
            dest = Path(self.app.store.dir) / f"background{ext}"
            shutil.copyfile(path, dest)
            cfg = Config(**self.app.cfg.to_dict())
            cfg.background_image = str(dest)
            self.app.apply_config(cfg)
            self.refresh()
            messagebox.showinfo("已保存", "背景已更新，下次打断就会用上它～", parent=self.root)
        except Exception as exc:
            messagebox.showerror("设置失败", str(exc), parent=self.root)

    def _save_blur(self) -> None:
        cfg = Config(**self.app.cfg.to_dict())
        cfg.background_blur = float(self.var_blur.get())
        self.app.apply_config(cfg)
        self.lbl_saved.configure(text="背景强度已保存 ✓")
        self.root.after(2500, lambda: self.lbl_saved.configure(text=""))

    def _reset_bg(self) -> None:
        cfg = Config(**self.app.cfg.to_dict())
        cfg.background_image = ""
        self.app.apply_config(cfg)
        self.refresh()

    # ------------------------------------------------------------------ 刷新
    def refresh(self) -> None:
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return  # 退出过程中 root 已销毁
        st = self.app.status()
        p = st["presence"]
        m = st["machine"]
        if p["detected"]:
            # 状态行也必须跟两个开关的实际判据对齐：不写明“是否在计时”，用户会以为被多扣时间。
            if p["minimized"]:
                extra = "（已最小化，按设置继续计时）" if self.app.cfg.count_when_minimized else "（已最小化，不计时）"
            elif not p["foreground"]:
                extra = ("（不在前台，按设置继续计时）" if self.app.cfg.count_when_unfocused
                         else "（不在前台，不计时）")
            else:
                extra = ""
            head = f"状态：检测到 Tabbit{extra} · 窗口 {p['windows']} 个 · 进程 {','.join(map(str, p['pids']))}"
        else:
            head = f"状态：{p['reason']}，未开始计时"
        self.lbl_status.configure(text=head, fg=INK_SOFT if p["detected"] else MUTED)

        nxt = m["next_interrupt_in"]
        if m["phase"] == "extend":
            nxt_text = f"延长中，还剩 {mmss(nxt or 0)} 后再次打断"
        elif nxt is not None:
            nxt_text = f"本次使用 {human_duration(m['session_seconds'])} · 距离下次打断还有 {mmss(nxt)}"
        else:
            nxt_text = f"本次使用 {human_duration(m['session_seconds'])} · 不会打断"
        self.lbl_next.configure(text=nxt_text)

        sc = st["app"].get("selfcheck") or {}
        failed = [it for it in sc.get("items", []) if not it.get("ok")]
        if sc:
            text = "自检：" + str(sc.get("summary", ""))
            if failed:
                text += " · " + str(failed[0].get("hint", "")).strip()
            self.lbl_selfcheck.configure(text=text, fg=CORAL_DEEP if failed else MUTED)
        else:
            self.lbl_selfcheck.configure(text="自检：未运行", fg=MUTED)

        dx = st["app"].get("diagnostics") or {}
        note = str(dx.get("note") or "")
        if note:
            self.lbl_export.configure(text=note, fg=CORAL_DEEP if "失败" in note else INK_SOFT)
        else:
            self.lbl_export.configure(text="托盘右键「导出诊断包…」：生成排障用的 zip（只存本地、不上传）", fg=MUTED)

        today = st["today"]
        self.stat_labels["watched"].configure(text=today["watched_text"])
        self.stat_labels["interrupts"].configure(text=f"{today['interrupts']} 次")
        self.stat_labels["extends"].configure(text=f"{today['extends']} 次")

        bg = self.app.cfg.background_image
        if bg and Path(bg).exists():
            self.lbl_bg.configure(text=f"当前：{Path(bg).name}（模糊 {self.app.cfg.background_blur:g}）", fg=INK_SOFT)
        elif bg:
            self.lbl_bg.configure(text=f"当前：图片不存在（{Path(bg).name}），已回落默认背景", fg=CORAL_DEEP)
        else:
            self.lbl_bg.configure(text="当前：默认奶油渐变插画", fg=INK_SOFT)
