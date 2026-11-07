"""今日汇总窗口：托盘入口打开的只读小账本（Tk，仅 Windows 上使用）。"""
from __future__ import annotations

import tkinter as tk

from PIL import ImageTk

from ..dayview import DailyView, build_dayview
from . import art, theme as T

BG = "#FFF8F1"
CARD = "#FFFDFB"
BORDER = "#F0DED2"

INK = "#%02X%02X%02X" % T.INK
INK_SOFT = "#%02X%02X%02X" % T.INK_SOFT
MUTED = "#%02X%02X%02X" % T.MUTED
FAINT = "#%02X%02X%02X" % T.FAINT
CORAL = "#%02X%02X%02X" % T.CORAL
CORAL_DEEP = "#%02X%02X%02X" % T.CORAL_DEEP
BAR_NO = "#EBD9D3"
CHIP_HOVER = "#FFE3DB"

FONT = ("Microsoft YaHei UI", 10)
FONT_S = ("Microsoft YaHei UI", 9)
FONT_XS = ("Microsoft YaHei UI", 8)
FONT_NUM = ("Microsoft YaHei UI", 18, "bold")

W, H = 520, 660
HEADER_H = 120

KIND_LABELS = {"custom": "自定义", "grace": "应急缓冲", "persuaded": "被劝再看"}


class DayWindow:
    def __init__(self, root, store, on_refresh=None) -> None:
        self.root = root
        self.store = store
        self.on_refresh = on_refresh
        self._view: DailyView | None = None
        self._head_photo = None
        self._head_w = W

        self.window = tk.Toplevel(root)
        win = self.window
        win.title("Tabbit Guard · 今日汇总")
        win.configure(bg=BG)
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        x = max(0, (sw - W) // 2)
        y = max(32, int((sh - H) / 3))
        win.geometry(f"{W}x{H}+{x}+{y}")
        win.minsize(480, 600)
        win.protocol("WM_DELETE_WINDOW", self.close)

        self._head = tk.Canvas(win, width=W, height=HEADER_H, highlightthickness=0, bd=0, bg=BG)
        self._head.pack(fill="x")
        self._head_item = self._head.create_image(0, 0, anchor="nw")
        self._head.bind("<Configure>", self._on_head_configure)

        self._body = tk.Frame(win, bg=BG)
        self._body.pack(fill="both", expand=True, padx=18, pady=(10, 12))

        win.withdraw()  # 由 show() 首次亮相

    # ------------------------------------------------------------------ 对外
    def show(self) -> None:
        try:
            self.window.deiconify()
            self.window.lift()
            self.window.focus_force()
        except tk.TclError:
            return
        self.refresh()

    def refresh(self) -> None:
        win = self.window
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return

        try:
            view = build_dayview(self.store)
        except Exception:
            view = DailyView(date="")
        self._view = view

        self._update_header()
        self._rebuild_body(view)
        self._notify_refreshed()

    def close(self) -> None:
        """关闭窗口只是藏起来，不退出程序。"""
        try:
            self.window.withdraw()
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- 头部横幅
    def _on_head_configure(self, event) -> None:
        width = max(320, int(event.width))
        if abs(width - self._head_w) < 2:
            return
        self._head_w = width
        self._update_header()

    def _update_header(self) -> None:
        if not self._head.winfo_exists():
            return
        width = self._head_w
        img = art.build_backdrop((width, HEADER_H))
        view = self._view
        T.draw_text(img, (30, 24), "今日汇总", 30, fill=T.INK, anchor="la")
        day = view.date if view and view.date else "今天"
        T.draw_text(img, (31, 70), f"{day} · 今天的小账本", 14, fill=T.INK_SOFT, anchor="la")
        T.draw_text(img, (31, 94), "今天也辛苦啦，来看看今天的小账本～", 12, fill=T.MUTED, anchor="la")
        T.paste_center(img, art.clock_badge(46), (width - 52, 58))
        T.paste_center(img, art.heart(18, T.CORAL_SOFT, 12), (width - 96, 98))
        self._head_photo = ImageTk.PhotoImage(img.convert("RGB"))
        self._head.itemconfigure(self._head_item, image=self._head_photo)

    # -------------------------------------------------------------------- 卡片
    def _rebuild_body(self, view: DailyView) -> None:
        for child in self._body.winfo_children():
            child.destroy()

        # 大数字卡
        stats = tk.Frame(self._body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        stats.pack(fill="x")
        for title, value, color in (
            ("今天累计观看", view.watched_text or "0 分钟", CORAL_DEEP),
            ("被打断", f"{view.interrupts} 次", INK),
            ("延长", f"{view.extends} 次", INK),
        ):
            col = tk.Frame(stats, bg=CARD)
            col.pack(side="left", expand=True, fill="x", pady=12)
            tk.Label(col, text=title, bg=CARD, fg=MUTED, font=FONT_S).pack()
            tk.Label(col, text=value, bg=CARD, fg=color, font=FONT_NUM).pack(pady=(2, 0))

        # 三问答案分布
        inner = self._card("三问答案分布")
        for i, qid in enumerate(("q1", "q2", "q3"), start=1):
            dist = view.answer_dist.get(qid, {"yes": 0, "no": 0})
            self._bar_row(inner, i, dist.get("yes", 0), dist.get("no", 0))
        tk.Label(
            inner,
            text=f"结论很好 {view.verdicts.get('good', 0)} 次 · 想再看 {view.verdicts.get('soft', 0)} 次",
            bg=CARD, fg=INK_SOFT, font=FONT_S, anchor="w",
        ).pack(fill="x", pady=(9, 0))
        if view.quizzes == 0:
            tk.Label(inner, text="今天还没有回答过三问，关一次程序就会记下来啦～",
                     bg=CARD, fg=FAINT, font=FONT_XS, anchor="w").pack(fill="x", pady=(3, 0))

        # 最近一次延长
        inner = self._card("最近一次延长")
        le = view.last_extend
        if le:
            hhmm = str(le.get("time") or "")[:5]
            minutes = le.get("minutes", 0)
            mins_txt = f"{minutes:g}" if isinstance(minutes, (int, float)) else str(minutes)
            kind = KIND_LABELS.get(str(le.get("extend_kind", "")), str(le.get("extend_kind") or "自定义"))
            text = f"今天 {hhmm} 延长 {mins_txt} 分钟（{kind}）" if hhmm else f"今天延长 {mins_txt} 分钟（{kind}）"
            tk.Label(inner, text=text, bg=CARD, fg=INK, font=FONT, anchor="w").pack(fill="x")
            if view.extends:
                tk.Label(inner, text=f"今天共延长 {view.extends} 次 · 合计 {view.extend_min} 分钟",
                         bg=CARD, fg=MUTED, font=FONT_S, anchor="w").pack(fill="x", pady=(3, 0))
        else:
            tk.Label(inner, text="今天还没延长过", bg=CARD, fg=INK, font=FONT, anchor="w").pack(fill="x")
            tk.Label(inner, text="延长之后，这里会写下最近一次的小记录～",
                     bg=CARD, fg=FAINT, font=FONT_XS, anchor="w").pack(fill="x", pady=(3, 0))

        # 底部：数据来源 + 手动刷新
        foot = tk.Frame(self._body, bg=BG)
        foot.pack(fill="x", pady=(10, 0))
        tk.Label(
            foot, text=self._source_text(), bg=BG, fg=FAINT, font=FONT_XS,
            anchor="w", justify="left", wraplength=max(260, self._head_w - 130),
        ).pack(side="left", fill="x", expand=True)
        tk.Button(
            foot, text="刷新", command=self.refresh, bg=CARD, fg=CORAL_DEEP, font=FONT_S,
            activebackground=CHIP_HOVER, activeforeground=CORAL_DEEP, relief="solid", bd=1,
            padx=12, pady=2, cursor="hand2",
        ).pack(side="right", padx=(8, 0))

    def _card(self, title: str) -> tk.Frame:
        outer = tk.Frame(self._body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        outer.pack(fill="x", pady=(10, 0))
        tk.Label(outer, text=title, bg=CARD, fg=INK_SOFT, font=FONT_S,
                 anchor="w").pack(fill="x", padx=13, pady=(8, 1))
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill="x", padx=13, pady=(0, 11))
        return inner

    def _bar_row(self, parent: tk.Frame, index: int, yes: int, no: int) -> None:
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", pady=(5, 0))
        top = tk.Frame(row, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text=f"第 {index} 问", bg=CARD, fg=INK_SOFT, font=FONT_S,
                 anchor="w").pack(side="left")
        tk.Label(top, text=f"是 {yes} · 否 {no}", bg=CARD, fg=MUTED, font=FONT_S,
                 anchor="e").pack(side="right")
        bar = tk.Canvas(row, height=8, bg=CARD, highlightthickness=0, bd=0)
        bar.pack(fill="x", pady=(3, 1))
        bar.bind("<Configure>", lambda event, canvas=bar, y=yes, n=no: self._draw_bar(canvas, y, n))

    def _draw_bar(self, canvas: tk.Canvas, yes: int, no: int) -> None:
        width = max(1, canvas.winfo_width())
        canvas.delete("all")
        total = yes + no
        if total <= 0:
            canvas.create_rectangle(0, 2, width, 7, fill="#F4E8E2", outline="")
            return
        split = width * yes / total
        if yes:
            canvas.create_rectangle(0, 2, max(2, split), 7, fill=CORAL, outline="")
        if no:
            canvas.create_rectangle(split, 2, width, 7, fill=BAR_NO, outline="")

    # -------------------------------------------------------------------- 其它
    def _source_text(self) -> str:
        try:
            return f"数据来源：{self.store.quiz_dir / '*.jsonl'}"
        except Exception:
            return "数据来源：quiz\\*.jsonl"

    def _notify_refreshed(self) -> None:
        cb = self.on_refresh
        if cb is None or getattr(cb, "__func__", None) is DayWindow.refresh:
            return
        try:
            cb()
        except Exception:
            pass
