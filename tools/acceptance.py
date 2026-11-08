"""一条命令跑端到端验收：模拟 Tabbit 出现 → 计时 → 全屏打断 → 延长 3 分钟 → 再打断
→ 关闭 → 三问阻断 → 答完退出 → 日汇总写盘。可重复运行（每轮独立临时数据目录）。

用法：
  .\\.venv\\Scripts\\python.exe tools\\acceptance.py --rounds 3
  .\\.venv\\Scripts\\python.exe tools\\acceptance.py --rounds 3 --backend tk   # 兜底后端
  .\\.venv\\Scripts\\python.exe tools\\acceptance.py --reset                   # 清空验收工作目录

退出码 0 = 全部通过；1 = 有步骤失败（表格里能看到具体环节）。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guard.config import Config, save_config  # noqa: E402
from guard.dayview import build_dayview  # noqa: E402
from guard.ipc import send_command  # noqa: E402
from guard.store import Store, local_date  # noqa: E402
from guard.winutil import (  # noqa: E402
    foreground_hwnd, monitors, primary_work_area, visible_window_count_for_pid, virtual_screen,
)

WM_CLOSE = 0x0010

WORK = Path(tempfile.gettempdir()) / "tabbit_guard_acceptance"


class StepFail(Exception):
    pass


@dataclass
class Row:
    step: str
    ok: bool
    detail: str
    seconds: float


def _status(data_dir: Path) -> dict | None:
    return send_command(data_dir, {"cmd": "status"}, timeout=1.0)


def _wait(data_dir: Path, pred, timeout: float, desc: str, interval: float = 0.15) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        st = _status(data_dir)
        if st is not None:
            last = st
            try:
                if pred(st):
                    return st
            except Exception:
                pass
        time.sleep(interval)
    raise StepFail(f"等待超时（{timeout:.1f}s）：{desc}；最后状态={json.dumps(last, ensure_ascii=False)[:600]}")


def _wait_soft(data_dir: Path, pred, timeout: float) -> bool:
    """等待但不抛异常：用于“先试 A 路径，不行再走 B”的探测。"""
    try:
        _wait(data_dir, pred, timeout, desc="soft")
        return True
    except Exception:
        return False


def _step(rows: list[Row], name: str, fn) -> None:
    t0 = time.monotonic()
    try:
        detail = fn() or ""
        rows.append(Row(name, True, str(detail), time.monotonic() - t0))
    except Exception as exc:
        rows.append(Row(name, False, str(exc)[:900], time.monotonic() - t0))
        raise StepFail(f"{name} 失败：{exc}") from exc


def _print_table(rows: list[Row], title: str) -> None:
    print(f"\n=== {title} ===")
    print(f"{'步骤':<30} {'结果':<6} {'耗时':>7}  说明")
    print("-" * 100)
    for r in rows:
        print(f"{r.step:<30} {'PASS' if r.ok else 'FAIL':<6} {r.seconds:>6.2f}s  {r.detail}")


def _pid_alive(pid: int) -> bool:
    """用 Win32 判断进程是否存活（不引入 psutil 依赖）。"""
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    try:
        code = ctypes.c_ulong(0)
        if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == 259  # STILL_ACTIVE
        return True
    finally:
        kernel32.CloseHandle(h)


ARGS = None  # main() 里赋值；_spawn 等辅助函数据此判断用源码还是分发 exe


def _entry_cmd(args, data_dir: Path | None) -> list[str]:
    """启动命令：默认用源码；--exe 时改用分发目录里的冻结程序（无参数差异）。"""
    exe = getattr(args, "exe", None)
    if exe:
        base = [str(Path(exe)), "--hidden", "--test-mode"]
    else:
        base = [sys.executable, "-u", str(ROOT / "run.py"), "--hidden", "--test-mode"]
    if data_dir is not None:
        base += ["--data-dir", str(data_dir)]
    return base


def _entry_cwd(args) -> str:
    exe = getattr(args, "exe", None)
    return str(Path(exe).resolve().parent) if exe else str(ROOT)


def run_round(idx: int, args) -> list[Row]:
    data_dir = WORK / f"round-{idx}"
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "app.log"
    run_date = local_date()  # 钉住“今天”，跨零点也按同一日期统计

    interval_sec = float(args.interval)
    scale = interval_sec / (20 * 60.0)
    cfg = Config(
        interval_min=20.0,
        grace_min=5.0,
        time_scale=scale,
        overlay_backend=args.backend,
        absent_end_sec=90,
        overlay_topmost=bool(getattr(args, "topmost", False)),
    ).normalized()
    save_config(cfg, data_dir / "config.json")

    rows: list[Row] = []
    proc = None
    host_pid = None
    app_pid = None
    try:
        # ---------------------------------------------------------- 启动
        def start():
            nonlocal proc
            log = log_path.open("w", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "TABBIT_GUARD_DATA"}
            env["TABBIT_GUARD_FAKE_DATE"] = run_date
            proc = subprocess.Popen(
                _entry_cmd(args, data_dir),
                cwd=_entry_cwd(args), stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                env=env,
            )
            st = _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动（控制通道可应答）")
            raw = json.loads((data_dir / "instance.json").read_text(encoding="utf-8")) if (data_dir / "instance.json").exists() else {}
            return f"pid={proc.pid} 端口={raw.get('port')} 已就绪，tick_age={st['app']['tick_age_ms']}ms"

        _step(rows, "1. 启动程序（一条命令）", start)
        app_pid = proc.pid

        # ------------------------------------------------- 模拟 Tabbit 出现
        def presence():
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            st = _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting",
                       timeout=15, desc="进入计时")
            return (f"标题样本={st['presence']['title']!r} 窗口={st['presence']['windows']} 个 "
                    f"阶段={st['machine']['phase']}")

        _step(rows, "2. 模拟 Tabbit 窗口出现 → 计时", presence)

        # ------------------------------------------ 2a. 锁屏/休眠 → 暂停计时
        def lock_pause():
            st0 = _status(data_dir)
            if not st0:
                raise StepFail("读不到状态")
            if not st0["system"]["listener"]:
                raise StepFail("Win32 电源/锁屏监听没有启动（system.listener=False）")
            send_command(data_dir, {"cmd": "power_event", "kind": "lock"})
            st1 = _wait(data_dir, lambda s: s["system"]["suspended"], timeout=4, desc="锁屏 → 暂停")
            t0 = st1["machine"]["since_break"]
            time.sleep(1.6)
            st2 = _status(data_dir)
            if not st2 or not st2["system"]["suspended"]:
                raise StepFail("锁屏暂停状态丢失")
            t1 = st2["machine"]["since_break"]
            if abs(t1 - t0) > 0.3:
                raise StepFail(f"锁屏期间仍在计时：{t0}s → {t1}s")
            send_command(data_dir, {"cmd": "power_event", "kind": "unlock"})
            st3 = _wait(data_dir, lambda s: not s["system"]["suspended"], timeout=4, desc="解锁 → 继续")
            t2 = st3["machine"]["since_break"]
            time.sleep(1.2)
            st4 = _status(data_dir)
            t3 = st4["machine"]["since_break"]
            if t3 - t2 < 0.5:
                raise StepFail(f"解锁后没有恢复计时：{t2}s → {t3}s")
            evts = Store(data_dir).read_events(run_date)
            if not any(e.get("type") == "system_pause" and e.get("source") == "simulated" for e in evts):
                raise StepFail("缺少 system_pause 事件")
            if not any(e.get("type") == "system_resume" and e.get("source") == "simulated" for e in evts):
                raise StepFail("缺少 system_resume 事件")
            return (f"锁屏时计时 {t0}s，冻结 1.6s 后仍为 {t1}s；解锁后继续到 {t3}s；"
                    f"事件与 Win32 监听均已验证")

        _step(rows, "2a. 锁屏/休眠暂停计时（模拟事件）", lock_pause)

        # ------------------------------------------------------- 首次打断
        def first_interrupt():
            nonlocal host_pid
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=interval_sec + 60,
                       desc="第一次全屏打断")
            win = st["app"]["overlay_window"] or {}
            vx, vy, vw, vh = virtual_screen()
            expect = [vx, vy, vx + vw, vy + vh]
            if st["app"]["backend"] != args.backend:
                raise StepFail(f"后端不是 {args.backend}，实际 {st['app']['backend']}")
            if args.backend == "web":
                rect = win.get("rect") or []
                if rect != expect:
                    raise StepFail(f"覆盖层没有覆盖整个虚拟桌面：实际 {rect} 期望 {expect}")
                want_top = bool(getattr(args, "topmost", False))
                if bool(win.get("topmost")) != want_top:
                    raise StepFail(f"置顶状态与配置不符：topmost={win.get('topmost')} 期望 {want_top}")
                if want_top and not win.get("foreground"):
                    raise StepFail("置顶模式下覆盖层没有拿到前台焦点")
            else:
                bounds = win.get("bounds") or []
                if list(bounds[:2]) != [vx, vy] or list(bounds[2:]) != [vw, vh]:
                    raise StepFail(f"tk 兜底覆盖层未铺满虚拟桌面：{bounds}")
            if st["app"]["overlay_count"] != 1:
                raise StepFail(f"重复弹窗：overlay_count={st['app']['overlay_count']}")
            host_pid = st["app"].get("overlay_pid")
            detail = f"后端={st['app']['backend']} topmost/foreground 已校验"
            if win.get("rect"):
                detail += f" rect={win['rect']}"
            return detail + f" 已计时 {st['machine']['since_break']}s"

        _step(rows, "3. 到点全屏打断（置顶/抢焦点/全屏）", first_interrupt)

        # ---------------------------------------- 3a. Alt+F4（WM_CLOSE）拦截
        def alt_f4_blocked():
            st = _status(data_dir) or {}
            win = st["app"]["overlay_window"] or {}
            hwnd = int(win.get("hwnd") or 0)
            if args.backend != "web" or not hwnd:
                return "tk 兜底后端没有原生 WebView2 窗口，此断言由 web 后端负责"
            ok = bool(ctypes.windll.user32.PostMessageW(wt.HWND(hwnd), WM_CLOSE, 0, 0))
            if not ok:
                raise StepFail("PostMessage(WM_CLOSE) 投递失败")
            time.sleep(1.4)
            st2 = _status(data_dir)
            if not st2 or not st2["app"]["running"]:
                raise StepFail("WM_CLOSE 让进程退出了（Alt+F4 拦截失效）")
            if not st2["app"]["overlay"]:
                raise StepFail("WM_CLOSE 把打断界面关掉了（旁路生效）")
            if st2["app"]["overlay_count"] != st["app"]["overlay_count"]:
                raise StepFail("WM_CLOSE 后出现重复弹窗")
            evts = Store(data_dir).read_events(run_date)
            blocked = [e for e in evts if e.get("type") == "close_blocked"
                       and e.get("reason") == "native_window_close"]
            if not blocked:
                raise StepFail("缺少 close_blocked(reason=native_window_close) 证据")
            return f"WM_CLOSE→hwnd={hwnd}；进程与覆盖层仍在，close_blocked 已记 {len(blocked)} 条"

        _step(rows, "3a. Alt+F4 模拟（PostMessage WM_CLOSE）", alt_f4_blocked)

        # -------------------------------------------- 3b. 多屏 / DPI 覆盖校验
        def monitors_and_dpi():
            mons = monitors()
            if not mons:
                raise StepFail("枚举不到任何显示器")
            vx, vy, vw, vh = virtual_screen()
            expect = [vx, vy, vx + vw, vy + vh]
            st = _status(data_dir) or {}
            win = st["app"]["overlay_window"] or {}
            if args.backend == "web":
                ov_rect = list(win.get("rect") or [])
            else:
                b = list(win.get("bounds") or [])
                ov_rect = [b[0], b[1], b[0] + b[2], b[1] + b[3]] if b else []
            if ov_rect != expect:
                raise StepFail(f"覆盖层矩形 {ov_rect} != 虚拟桌面 {expect}")
            work = primary_work_area()
            if not (ov_rect[0] <= work[0] and ov_rect[1] <= work[1]
                    and ov_rect[2] >= work[0] + work[2] and ov_rect[3] >= work[1] + work[3]):
                raise StepFail(f"覆盖层没有盖住主屏有效区：overlay={ov_rect} work={work}")
            for m in mons:
                r = m["rect"]
                if not (ov_rect[0] <= r[0] and ov_rect[1] <= r[1] and ov_rect[2] >= r[2] and ov_rect[3] >= r[3]):
                    raise StepFail(f"显示器 {m['device']} 未被覆盖：{r} vs {ov_rect}")
            names = "; ".join(
                f"{m['device']} {m['width']}x{m['height']}@{m['dpi']}dpi{'/主' if m['primary'] else ''}"
                for m in mons)
            return f"{len(mons)} 台显示器：{names}；主屏有效区 {work} 已覆盖"

        _step(rows, "3b. 多屏与主屏有效区覆盖", monitors_and_dpi)

        # ------------------------------------------------------ 延长 3 分钟
        def extend():
            send_command(data_dir, {"cmd": "overlay_click", "key": "extend:3"})
            st = _wait(data_dir, lambda s: (not s["app"]["overlay"]) and s["machine"]["phase"] == "extend",
                       timeout=6, desc="延长后收起覆盖层")
            if st["today"]["extends"] != 1 or st["today"]["extend_minutes"] != 3:
                raise StepFail(f"延长记录不对：{st['today']}")
            return f"已延长 3 分钟（实得 {st['machine']['extra_left']}s，缩放 x{scale:.4f}）"

        _step(rows, "4. 点击“延长 3 分钟”", extend)

        # --------------------------------------------------- 第二次打断
        def second_interrupt():
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=22, desc="延长到期再次打断")
            if st["app"]["overlay_count"] != 2:
                raise StepFail(f"重复弹窗：overlay_count={st['app']['overlay_count']}")
            if st["today"]["interrupts"] != 2:
                raise StepFail(f"今日打断次数={st['today']['interrupts']}，应为 2")
            return f"overlay_count=2 第 {st['today']['interrupts']} 次打断"

        _step(rows, "5. 延长到期 → 再次全屏打断", second_interrupt)

        # ------------------------------------------------------ 关闭被三问拦住
        def gate_blocks():
            if args.backend == "web":
                # HTML 三问层：close 只打开问卷，不退出
                send_command(data_dir, {"cmd": "overlay_click", "key": "quit"})
                time.sleep(1.2)
                # 绕开页面直接命令主程序“关闭”= 无答案旁路，必须被拒绝并留证
                send_command(data_dir, {"cmd": "overlay_action", "key": "quit"})
                time.sleep(1.2)
                st = _status(data_dir)
                if not st or not st["app"]["running"]:
                    raise StepFail("未答三问却退出成功了（阻断失效）")
                if not st["app"]["overlay"]:
                    raise StepFail("点关闭后打断界面被关掉了（旁路生效）")
                events = Store(data_dir).read_events()
                if any(e.get("type") == "quit" for e in events):
                    raise StepFail("未答三问却写了退出记录")
                if not any(e.get("type") == "close_blocked" for e in events):
                    raise StepFail("缺少 close_blocked 记录（答案缺失没有留证）")
                return "点关闭只打开三问；点“真的关掉”被拒绝，已记 close_blocked"
            send_command(data_dir, {"cmd": "overlay_click", "key": "quit"})
            st = _wait(data_dir, lambda s: s["app"]["gate"], timeout=8, desc="三问界面出现")
            if st["gate"]["answered"]:
                raise StepFail("三问界面初始就有答案")
            if st["gate"]["complete"]:
                raise StepFail("三问未答却已允许退出")
            # 试图直接点“记录并退出”（按钮此时应为禁用）
            send_command(data_dir, {"cmd": "gate_click", "key": "confirm_quit"})
            time.sleep(0.8)
            st2 = _status(data_dir)
            if not st2 or not st2["app"]["running"] or not st2["app"]["gate"]:
                raise StepFail("未答三问却退出成功了（阻断失效）")
            events = Store(data_dir).read_events()
            if any(e.get("type") == "quit" for e in events):
                raise StepFail("未答三问却写了退出记录")
            return "直接点“记录并退出”被拦住，程序仍在运行、未写退出记录"

        _step(rows, "6. 关闭 → 被三个问题拦住", gate_blocks)

        # --------------------------------------------------------- 逐个回答
        def answers():
            if args.backend == "web":
                for key, qid, want in (("quiz:yes", "q1", True), ("quiz:yes", "q2", True), ("quiz:no", "q3", False)):
                    send_command(data_dir, {"cmd": "overlay_click", "key": key})
                    time.sleep(0.35)
                    send_command(data_dir, {"cmd": "overlay_click", "key": "quiz:next"})
                    time.sleep(0.35)
                st = _wait(data_dir, lambda s: s["app"].get("quiz_answers"), timeout=8, desc="页面回传三问答案")
                a = st["app"]["quiz_answers"]
                if (a.get("q1"), a.get("q2"), a.get("q3")) != (True, True, False):
                    raise StepFail(f"答案回传不对：{a}")
                recs = Store(data_dir).read_quiz(run_date)
                if not recs:
                    raise StepFail("三问答案没有落到 quiz/YYYY-MM-DD.jsonl")
                return f"页面回传 {a}；quiz JSONL 已写 {len(recs)} 条"
            answers = {"q1": "yes", "q2": "yes", "q3": "no"}
            for qid, val in answers.items():
                send_command(data_dir, {"cmd": "gate_click", "key": f"answer:{qid}:{val}"})
                _wait(data_dir, lambda s, q=qid, v=val: s["gate"]["answered"].get(q) == v,
                      timeout=4, desc=f"记录 {qid}={val}")
            st = _wait(data_dir, lambda s: s["gate"]["complete"], timeout=5, desc="三问答完")
            return f"答案={st['gate']['answered']}"

        _step(rows, "7. 依次回答三个问题", answers)

        # ---------------------------------------------------------- 确认退出
        def confirm():
            final = _status(data_dir) or {}
            key = "quiz:really" if args.backend == "web" else "confirm_quit"
            cmd = {"cmd": "overlay_click", "key": key} if args.backend == "web" else {"cmd": "gate_click", "key": key}
            send_command(data_dir, cmd)
            t0 = time.monotonic()
            # 程序里有 8s 兜底强杀（_hard_exit_guard）；首次冷启动那轮 Tk 线程可能被拖住几秒，
            # 退出链路 8+数秒很正常，给 25s（真机正常 1–3s）
            deadline = t0 + 25
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return (f"进程已退出（exit={proc.returncode}，用时 {time.monotonic() - t0:.1f}s），"
                            f"退出前 overlay_count={final['app']['overlay_count']}")
                time.sleep(0.1)
            raise StepFail(f"点了{'退出' if args.backend == 'tk' else '“真的关掉”'}但 25s 内进程没有退出")

        _step(rows, "8. 答完 → 记录并退出", confirm)

        # -------------------------------------------------------- 数据落盘
        def disk():
            store = Store(data_dir)
            today = run_date
            s = store.summary(today)
            events = store.read_events(today)
            answers = [e for e in events if e.get("type") == "answer"]
            quits = [e for e in events if e.get("type") == "quit"]
            if len(answers) != 3:
                raise StepFail(f"落盘答案数量={len(answers)}，应为 3")
            if s.interrupts != 2:
                raise StepFail(f"日汇总打断次数={s.interrupts}，应为 2")
            if s.extends != 1 or s.extend_min != 3:
                raise StepFail(f"日汇总延长={s.extends}/{s.extend_min} 分钟，应为 1/3")
            if not quits:
                raise StepFail("没有 quit 结算事件")
            recs = store.read_quiz(today)
            quizzes = [r for r in recs if r.get("record") == "quiz"
                       or ("q1" in r and "minutes" not in r and "index" not in r)]
            if len(quizzes) != 1:
                raise StepFail(f"quiz JSONL 三问记录数={len(quizzes)}，应为 1（总记录 {len(recs)}）")
            rec = quizzes[-1]
            if (rec.get("q1"), rec.get("q2"), rec.get("q3")) != (True, True, False):
                raise StepFail(f"quiz 答案不对：{rec}")
            if rec.get("verdict") != "good":
                raise StepFail(f"quiz 判定={rec.get('verdict')}，应为 good")
            if rec.get("today_interrupt_index") != 2:
                raise StepFail(f"quiz 记录的当天第几次打断={rec.get('today_interrupt_index')}，应为 2")
            if float(rec.get("today_watched_seconds") or 0) <= 0:
                raise StepFail("quiz 记录缺少当天累计观看时长")
            if rec.get("source") != args.backend:
                raise StepFail(f"quiz 来源={rec.get('source')}，应为 {args.backend}")
            # 托盘日汇总视图：只读 quiz/*.jsonl
            dv = build_dayview(store, today)
            if dv.interrupts != 2:
                raise StepFail(f"日汇总视图打断={dv.interrupts}，应为 2")
            if dv.extends != 1 or dv.extend_min != 3:
                raise StepFail(f"日汇总视图延长={dv.extends}/{dv.extend_min} 分钟，应为 1/3")
            if dv.answer_dist["q1"].get("yes") != 1 or dv.answer_dist["q3"].get("no") != 1:
                raise StepFail(f"三问分布不对：{dv.answer_dist}")
            if not dv.last_extend or int(dv.last_extend.get("minutes") or 0) != 3:
                raise StepFail(f"最近一次延长记录不对：{dv.last_extend}")
            expected = interval_sec + 3 * 60 * scale
            drift = abs(s.watched_sec - expected)
            if drift > 2.0:
                raise StepFail(f"计时漂移 {drift:.1f}s 超过 2s（实际 {s.watched_sec}s，期望 {expected:.1f}s）")
            if not (data_dir / "state.json").exists():
                raise StepFail("state.json 未写盘")
            return (f"观看 {s.watched_text}({s.watched_sec}s≈{expected:.1f}s,漂移{drift:.2f}s) "
                    f"打断 {s.interrupts} 次 / 延长 {s.extends} 次 {s.extend_min} 分钟 / 答案 {len(answers)} 条 / "
                    f"quiz {rec['verdict']} 第{rec['today_interrupt_index']}次打断 / 日汇总 {len(recs)} 条记录")

        _step(rows, "9. 日汇总与答案落盘校验", disk)

        # -------------------------------------------------------- 无残留
        def cleanup_check():
            if proc.poll() is None:
                raise StepFail("应用进程仍在运行")
            if visible_window_count_for_pid(proc.pid):
                raise StepFail("应用仍有可见窗口")
            if host_pid:
                # 宿主在后台线程里收尾（wait 2.5s 后强杀），给最多 6s 真正退出
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and _pid_alive(host_pid):
                    time.sleep(0.1)
                if _pid_alive(host_pid):
                    raise StepFail(f"全屏层宿主进程 {host_pid} 残留")
                if visible_window_count_for_pid(host_pid):
                    raise StepFail(f"全屏层宿主 {host_pid} 还有可见窗口")
            return f"应用 pid={proc.pid} 已退出；宿主 pid={host_pid} 无残留进程/窗口"

        _step(rows, "10. 无残留进程/窗口", cleanup_check)

    except StepFail:
        pass
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    if args.verbose:
        print(f"\n日志：{log_path}")
    return rows


def _scenario_env(name: str, args, *, monitor: str = "all") -> tuple[Path, float, float]:
    data_dir = WORK / name
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    scale = float(args.interval) / (20 * 60.0)
    cfg = Config(interval_min=20.0, grace_min=5.0, time_scale=scale,
                 overlay_backend=args.backend, overlay_monitor=monitor,
                 absent_end_sec=90,
                 overlay_topmost=bool(getattr(args, "topmost", False))).normalized()
    save_config(cfg, data_dir / "config.json")
    return data_dir, float(args.interval), scale


def _spawn(data_dir: Path, run_date: str, env_extra: dict | None = None):
    log = (data_dir / "app.log").open("w", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "TABBIT_GUARD_DATA"}
    env["TABBIT_GUARD_FAKE_DATE"] = run_date
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    proc = subprocess.Popen(
        _entry_cmd(ARGS, data_dir),
        cwd=_entry_cwd(ARGS), stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        env=env,
    )
    return proc, log


def _stop(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=6)
    except Exception:
        proc.kill()


def run_persuade(args) -> list[Row]:
    """场景 B：三问答完但结论不够好 → “再给我 5 分钟” → 覆盖层关闭、计时继续 5 分钟。"""
    data_dir, interval_sec, scale = _scenario_env("scenario-persuade", args)
    run_date = local_date()
    rows: list[Row] = []
    proc = None
    try:
        def start():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date)
            _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            return f"pid={proc.pid}"

        _step(rows, "B1. 启动", start)

        def counting():
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            st = _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting", 6, "进入计时")
            return f"phase={st['machine']['phase']}"

        _step(rows, "B2. 模拟 Tabbit 可见 → 计时", counting)

        def first_interrupt():
            _wait(data_dir, lambda s: s["app"]["overlay"] and s["app"]["overlay_count"] >= 1,
                  timeout=interval_sec + 15, desc="第一次全屏打断")
            return "全屏打断已出现"

        _step(rows, "B3. 到点全屏打断", first_interrupt)

        def answer_soft():
            send_command(data_dir, {"cmd": "overlay_click", "key": "quit"})
            time.sleep(1.0)
            for key in ("quiz:no", "quiz:next", "quiz:yes", "quiz:next", "quiz:no", "quiz:next"):
                send_command(data_dir, {"cmd": "overlay_click", "key": key})
                time.sleep(0.35)
            st = _wait(data_dir, lambda s: s["app"].get("quiz_answers"), timeout=8, desc="回传三问答案")
            a = st["app"]["quiz_answers"]
            if (a.get("q1"), a.get("q2"), a.get("q3")) != (False, True, False):
                raise StepFail(f"答案不对：{a}")
            recs = Store(data_dir).read_quiz(run_date)
            quizzes = [r for r in recs if r.get("record") == "quiz"
                       or ("q1" in r and "minutes" not in r and "index" not in r)]
            if not quizzes or quizzes[-1].get("verdict") != "soft":
                raise StepFail(f"quiz 未落盘 soft 结论：{recs}")
            return "答案=否/是/否，verdict=soft"

        _step(rows, "B4. 答完但结论不够好（劝阻前）", answer_soft)

        def persuade_extend():
            send_command(data_dir, {"cmd": "overlay_click", "key": "quiz:extend"})
            st = _wait(data_dir, lambda s: (not s["app"]["overlay"]) and s["machine"]["phase"] == "extend",
                       timeout=8, desc="覆盖层关闭并进入 5 分钟延长")
            left = st["machine"]["extra_left"]
            if left < 5 * 60 * scale - 1.5:
                raise StepFail(f"延长时长不足：extra_left={left}s")
            ev = [e for e in Store(data_dir).read_events() if e.get("type") == "extend"]
            if not ev or ev[-1].get("kind") != "persuaded" or int(ev[-1].get("minutes", 0)) != 5:
                raise StepFail(f"extend 事件未标记 persuaded/5 分钟：{ev[-1] if ev else None}")
            return f"覆盖层已关，phase=extend，剩余 {left}s，事件 kind=persuaded 5 分钟"

        _step(rows, "B5. 劝阻分支“再给我 5 分钟”", persuade_extend)

        def shutdown():
            send_command(data_dir, {"cmd": "shutdown_force"})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return f"已退出 exit={proc.returncode}"
                time.sleep(0.1)
            raise StepFail("进程未退出")

        _step(rows, "B6. 收尾退出", shutdown)
    except StepFail:
        pass
    finally:
        _stop(proc)
    _print_table(rows, "场景 B：劝阻分支")
    return rows


def run_kill9(args) -> list[Row]:
    """场景 C：三问中途强杀 → 下次启动能读半截记录且不崩。"""
    data_dir, interval_sec, scale = _scenario_env("scenario-kill9", args)
    run_date = local_date()
    rows: list[Row] = []
    proc = None
    try:
        def start():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date)
            _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            return f"pid={proc.pid}"

        _step(rows, "C1. 启动", start)

        def interrupt():
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            _wait(data_dir, lambda s: s["app"]["overlay"] and s["app"]["overlay_count"] >= 1,
                  timeout=interval_sec + 15, desc="全屏打断")
            return "已进入打断"

        _step(rows, "C2. 打断中断", interrupt)

        def half_answer_then_kill():
            send_command(data_dir, {"cmd": "overlay_click", "key": "quit"})
            time.sleep(0.8)
            send_command(data_dir, {"cmd": "overlay_click", "key": "quiz:yes"})
            time.sleep(0.3)
            proc.kill()  # 模拟任务管理器强杀（不是正常退出）
            proc.wait(timeout=8)
            quiz = Store(data_dir).quiz_path(run_date)
            quiz.parent.mkdir(parents=True, exist_ok=True)
            with quiz.open("a", encoding="utf-8") as f:
                f.write('{"q1": true, "q2": fal')  # 半截行
            return f"已 kill pid，写入半截 quiz 行：{quiz.name}"

        _step(rows, "C3. 三问中途强杀主进程", half_answer_then_kill)

        def restart_and_read():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date)
            st = _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="强杀后重新启动")
            recs = Store(data_dir).read_quiz(run_date)
            if any(not isinstance(r, dict) for r in recs):
                raise StepFail("半截记录把读取弄崩了")
            summary = Store(data_dir).summary(run_date)
            if not st["app"]["running"]:
                raise StepFail("重启后未正常运行")
            return (f"重启 ok，phase={st['machine']['phase']}；"
                    f"半截记录被安全跳过（读到 {len(recs)} 条完整记录，日汇总 {summary.watched_sec}s）")

        _step(rows, "C4. 重新启动并读取半截记录", restart_and_read)

        def shutdown():
            send_command(data_dir, {"cmd": "shutdown_force"})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return f"已退出 exit={proc.returncode}"
                time.sleep(0.1)
            raise StepFail("进程未退出")

        _step(rows, "C5. 收尾退出", shutdown)
    except StepFail:
        pass
    finally:
        _stop(proc)
    _print_table(rows, "场景 C：强杀恢复")
    return rows


def run_dpi(args) -> list[Row]:
    """场景 D：多显示器枚举 + 125%/150% 虚拟缩放下覆盖层尺寸（不靠人眼）。"""
    rows: list[Row] = []

    def probe(scale: float, bounds: tuple[int, int, int, int] | None = None) -> str:
        from guard.ui.web_overlay import WebOverlay

        bounds = bounds or virtual_screen()
        ov = WebOverlay(None, bounds=bounds, start_timeout=35,
                        env_extra={"WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS":
                                   f"--force-device-scale-factor={scale}"})
        title_rect: dict = {}
        page: dict = {}
        try:
            m: dict = {}
            for _ in range(10):
                time.sleep(0.45)
                m = ov.metrics()
                if m and abs(float(m.get("dpr") or 0) - scale) <= 0.02:
                    break
            title_rect = ov.element_rect("#title", timeout=6) or {}
            page = ov.query_state(timeout=6) or {}
        finally:
            ov.close()
            ov.wait_exit(3.0)
        if not m:
            raise StepFail("覆盖层没有返回 metrics")
        vx, vy, vw, vh = bounds
        if list(m.get("rect") or []) != [vx, vy, vx + vw, vy + vh]:
            raise StepFail(f"物理窗口矩形不对：{m.get('rect')} vs {[vx, vy, vx + vw, vy + vh]}")
        if not m.get("covers_bounds"):
            raise StepFail(f"窗口没有铺满给定区域：{m}")
        dpr = float(m.get("dpr") or 0)
        if abs(dpr - scale) > 0.02:
            raise StepFail(f"devicePixelRatio={dpr}，期望 {scale}（强制缩放未生效）")
        screen = m.get("screen") or {}
        sw, sh = int(screen.get("width") or 0), int(screen.get("height") or 0)
        sx, sy, ssw, ssh = virtual_screen()  # 屏幕尺寸与窗口大小无关
        exp_sw, exp_sh = round(ssw / scale), round(ssh / scale)
        if abs(sw - exp_sw) > 2 or abs(sh - exp_sh) > 2:
            raise StepFail(f"CSS 屏幕 {sw}x{sh} != 物理 {ssw}x{ssh} / {scale} = {exp_sw}x{exp_sh}")
        iw, ih = int(m.get("innerWidth") or 0), int(m.get("innerHeight") or 0)
        exp_w, exp_h = round(vw / scale), round(vh / scale)
        # innerWidth 不含滚动条，允许最多 20 CSS px 的滚动条占位
        if not (exp_w - 20 <= iw <= exp_w + 2) or not (exp_h - 40 <= ih <= exp_h + 2):
            raise StepFail(f"CSS 视口 {iw}x{ih} 与窗口 {vw}x{vh} / {scale} = {exp_w}x{exp_h} 不符")
        eff = float(m.get("effective_scale") or 0)
        if abs(eff - scale) > 0.02:
            raise StepFail(f"物理/CSS 比例={eff}，期望 {scale}")
        tr = title_rect or {}
        title_text = str(page.get("title") or "")
        if not title_text:
            raise StepFail("页面 getState 没有返回标题（无法判定运行期标题是否正常）")
        if any(ch in title_text for ch in "鍓丆涓娊\ufffd"):
            raise StepFail(f"运行期标题出现 mojibake/替换字符：{title_text!r}")
        if not any("\u4e00" <= ch <= "\u9fff" for ch in title_text):
            raise StepFail(f"运行期标题不是中文：{title_text!r}")
        box = f"{float(tr.get('w') or 0):.0f}x{float(tr.get('h') or 0):.0f}" if tr else "取不到"
        if tr:
            x0, y0 = float(tr.get("x") or 0), float(tr.get("y") or 0)
            if x0 < -2 or y0 < -2 or x0 + float(tr.get("w") or 0) > iw + 2 \
                    or y0 + float(tr.get("h") or 0) > ih + 2:
                raise StepFail(f"标题盒越界（布局错位）：{tr} 视口 {iw}x{ih}")
        # 换行判据：单行标题盒宽远小于视口；一旦折行，盒子会逼近容器宽度
        wrapped = bool(tr) and float(tr.get("w") or 0) >= iw * 0.6
        return (f"x{scale:g}：dpr={dpr}；窗口 {vw}x{vh}；CSS 屏幕 {sw}x{sh}（期望 {exp_sw}x{exp_sh}）；"
                f"视口 {iw}x{ih}；比例={eff}；标题盒 {box}（{'换行' if wrapped else '单行'}）；"
                f"标题={title_text!r}（{len(title_text.encode('utf-8'))} 字节 UTF-8，无 mojibake）")

    try:
        mons = monitors()
        if not mons:
            raise StepFail("枚举不到显示器")

        def mon():
            work = primary_work_area()
            names = "; ".join(
                f"{m['device']} {m['width']}x{m['height']}@{m['dpi']}dpi{'/主' if m['primary'] else ''}"
                for m in mons)
            return f"{len(mons)} 台：{names}；主屏有效区={work}"

        _step(rows, "D1. 枚举显示器与有效 DPI", mon)
        _step(rows, "D2. 全屏 100% 缩放", lambda: probe(1.0))
        _step(rows, "D2b. 窗口 100% 缩放（960x540）",
              lambda: probe(1.0, (200, 120, 960, 540)))
        _step(rows, "D3. 全屏 125% 缩放", lambda: probe(1.25))
        _step(rows, "D4. 全屏 150% 缩放", lambda: probe(1.50))
        _step(rows, "D5. 窗口 125% 缩放（960x540）",
              lambda: probe(1.25, (200, 120, 960, 540)))
        _step(rows, "D6. 窗口 150% 缩放（960x540）",
              lambda: probe(1.50, (200, 120, 960, 540)))
    except StepFail:
        pass
    _print_table(rows, "场景 D：多屏 / DPI")
    return rows


def run_interval_hot(args) -> list[Row]:
    """场景 E：改 config.json 的 interval_min（20→25），不重启即按新值重算剩余时间。"""
    data_dir, interval_sec, scale = _scenario_env("scenario-interval", args)
    run_date = local_date()
    rows: list[Row] = []
    proc = None
    try:
        def start():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date)
            _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            return f"pid={proc.pid}，基线间隔 20 分钟（压缩 {interval_sec:.0f}s）"

        _step(rows, "E1. 启动（interval_min=20）", start)

        def counting():
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting",
                  timeout=6, desc="进入计时")
            target = interval_sec * 0.4
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                st = _status(data_dir) or {}
                if st["machine"]["since_break"] >= target:
                    return f"已计时 {st['machine']['since_break']}s（>40% 基线），剩余 {st['machine']['next_interrupt_in']}s"
                time.sleep(0.2)
            raise StepFail("等待 40% 基线超时")

        _step(rows, "E2. 计时到 40% 基线", counting)

        def rewrite():
            cfg = Config(interval_min=25.0, grace_min=5.0, time_scale=scale,
                         overlay_backend=args.backend, absent_end_sec=90).normalized()
            save_config(cfg, data_dir / "config.json")
            st = _wait(data_dir, lambda s: s["config"]["interval_min"] == 25.0, timeout=6,
                       desc="配置文件热更新生效")
            want = st["config"]["interval_seconds"]
            if abs(want - 25 * 60 * scale) > 0.2:
                raise StepFail(f"新间隔换算不对：interval_seconds={want}")
            return f"检测到 config_reload：interval_min=25，interval_seconds={want}s"

        _step(rows, "E3. 写 config.json → 25 分钟（不重启）", rewrite)

        def recompute():
            st = _status(data_dir) or {}
            remain = st["machine"]["next_interrupt_in"]
            if remain is None:
                raise StepFail("没有剩余时间")
            want = st["config"]["interval_seconds"] - st["machine"]["since_break"]
            if abs(remain - want) > 1.5:
                raise StepFail(f"剩余时间没有按新值重算：{remain}s，期望 {want:.1f}s")
            evts = [e for e in Store(data_dir).read_events(run_date) if e.get("type") == "config_reload"]
            if not evts or float(evts[-1].get("interval_min") or 0) != 25.0:
                raise StepFail(f"缺少 config_reload 事件：{evts[-1] if evts else None}")
            return f"剩余 {remain}s ≈ 25×60×{scale:.4f} − 已计时 {st['machine']['since_break']}s（{want:.1f}s）"

        _step(rows, "E4. 剩余时间按新间隔重算", recompute)

        def new_interrupt():
            st = _status(data_dir) or {}
            remain = st["machine"]["next_interrupt_in"] or 0
            t0 = time.monotonic()
            # 先等状态机到点（这一步才是“计时准不准”，不含 WebView2 冷启动耗时）
            _wait(data_dir, lambda s: s["machine"]["phase"] == "interrupt", timeout=remain + 8,
                  desc="按 25 分钟新间隔到点触发")
            elapsed = time.monotonic() - t0
            if elapsed < remain - 1.5 or elapsed > remain + 3.0:
                raise StepFail(f"按新间隔到点的时间不对：等了 {elapsed:.1f}s，期望 {remain:.1f}s")
            # 再等界面真正出现（WebView2 冷启动可能还要几秒；本机拥挤时单次冷启动曾 >25s）
            _wait(data_dir, lambda s: s["app"]["overlay"], timeout=50, desc="打断界面渲染出来")
            return f"新间隔到点：{elapsed:.1f}s（期望 {remain:.1f}s），界面已渲染"

        _step(rows, "E5. 下一轮按 25 分钟到点打断", new_interrupt)

        def shutdown():
            send_command(data_dir, {"cmd": "shutdown_force"})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return f"已退出 exit={proc.returncode}"
                time.sleep(0.1)
            raise StepFail("进程未退出")

        _step(rows, "E6. 收尾退出", shutdown)
    except StepFail:
        pass
    finally:
        _stop(proc)
    _print_table(rows, "场景 E：打断间隔热更新")
    return rows


def run_fallbacks(args) -> list[Row]:
    """场景 F：界面缺失/损坏、WebView2 缺失、配置非法 JSON —— 都不崩，降级并写日志。"""
    run_date = local_date()
    rows: list[Row] = []

    def launch(name: str, env_extra: dict, *, corrupt: Path | None = None,
               bad_config: bool = False):
        data_dir = WORK / name
        shutil.rmtree(data_dir, ignore_errors=True)
        data_dir.mkdir(parents=True, exist_ok=True)
        if bad_config:
            (data_dir / "config.json").write_text('{"interval_min": 25, "grace_min":', encoding="utf-8")
        else:
            save_config(Config(interval_min=240.0, grace_min=5.0,
                               overlay_backend=args.backend).normalized(),
                        data_dir / "config.json")
        if corrupt is not None:
            corrupt.write_text("<html><body>坏掉的界面</body></html>", encoding="utf-8")
        return data_dir

    def case(name: str, env_extra: dict, expect_reason: str | None, *,
             corrupt: Path | None = None, bad_config: bool = False) -> str:
        data_dir = launch(name, env_extra, corrupt=corrupt, bad_config=bad_config)
        proc, log = _spawn(data_dir, run_date, env_extra)
        try:
            st = _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            evts = Store(data_dir).read_events(run_date)
            if bad_config:
                if st["config"]["interval_min"] != 20.0:
                    raise StepFail(f"非法配置没有回落到默认 20 分钟：{st['config']}")
                if not any(e.get("type") == "config_invalid" for e in evts):
                    raise StepFail("缺少 config_invalid 日志")
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            _wait(data_dir, lambda s: s["machine"]["phase"] == "counting", timeout=6, desc="进入计时")
            send_command(data_dir, {"cmd": "interrupt"})
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=50, desc="强制打断")
            vx, vy, vw, vh = virtual_screen()
            win = st["app"]["overlay_window"] or {}
            if bad_config:
                if st["app"]["backend"] != "web":
                    raise StepFail(f"合法界面却降级到了 {st['app']['backend']}")
                if list(win.get("rect") or []) != [vx, vy, vx + vw, vy + vh]:
                    raise StepFail(f"配置非法时打断界面尺寸不对：{win.get('rect')}")
                send_command(data_dir, {"cmd": "overlay_action", "key": "study"})
                return "非法 JSON 不崩；按默认 20 分钟启动，打断界面仍是 web 后端 + 全屏"
            if st["app"]["backend"] != "tk":
                raise StepFail(f"应降级到 tk 静态界面，实际后端={st['app']['backend']}")
            bounds = win.get("bounds") or []
            if list(bounds[:2]) != [vx, vy] or list(bounds[2:]) != [vw, vh]:
                raise StepFail(f"降级界面没有铺满屏幕：{bounds}")
            evts = Store(data_dir).read_events(run_date)
            fbs = [e for e in evts if e.get("type") == "overlay_fallback"]
            if not fbs:
                raise StepFail("缺少 overlay_fallback 事件")
            reason = str(fbs[-1].get("reason", ""))
            if not reason.startswith(expect_reason or ""):
                raise StepFail(f"降级原因不对：{reason}（期望 {expect_reason}）")
            send_command(data_dir, {"cmd": "overlay_action", "key": "study"})
            return f"降级到 tk 静态界面，日志原因={reason.split(':', 1)[0]}"
        finally:
            send_command(data_dir, {"cmd": "shutdown_force"})
            try:
                proc.wait(timeout=8)
            except Exception:
                _stop(proc)
            log.close()

    html_missing = WORK / "missing-guard-screen.html"
    html_bad = WORK / "corrupt-guard-screen.html"

    def gate_case(name: str, env_extra: dict, expect_key: str, *,
                  corrupt: Path | None = None) -> str:
        """致命自检项（html）必须：exit 3、写 selfcheck_failed + 标记、不建任何界面。"""
        data_dir = launch(name, env_extra, corrupt=corrupt)
        proc, log = _spawn(data_dir, run_date, env_extra)
        try:
            code = proc.wait(timeout=90)
            if code != 3:
                raise StepFail(f"自检闸门退出码应为 3，实际 {code}")
            evts = Store(data_dir).read_events(run_date)
            fails = [e for e in evts if e.get("type") == "selfcheck_failed"]
            if not fails:
                raise StepFail("缺少 selfcheck_failed 事件")
            items = fails[-1].get("items") or []
            if not any(str(it.get("key")) == expect_key for it in items):
                raise StepFail(f"失败项里没有 {expect_key}：{items}")
            marker = data_dir / "selfcheck_failed.json"
            if not marker.exists():
                raise StepFail("缺少可供入口层读取的 selfcheck_failed.json 标记")
            if send_command(data_dir, {"cmd": "status"}, timeout=0.6):
                raise StepFail("闸门失败后仍有控制通道在应答（说明界面/进程没被阻断）")
            if (data_dir / "instance.json").exists():
                raise StepFail("闸门失败后仍写了 instance.json（说明托盘/面板被建起来了）")
            return (f"{expect_key} 阻断：exit={code}，selfcheck_failed 事件 + 标记齐全，无界面无 IPC")
        finally:
            _stop(proc)
            log.close()

    def f1():
        a = gate_case("fallback-html-missing", {"TABBIT_GUARD_HTML": str(html_missing)}, "html")
        b = gate_case("fallback-html-corrupt", {"TABBIT_GUARD_HTML": str(html_bad)}, "html",
                      corrupt=html_bad)
        return f"缺失：{a}；损坏：{b}"

    _step(rows, "F1. 界面缺失/损坏 → 启动闸门阻断（exit 3）", f1)
    _step(rows, "F2. WebView2 Runtime 缺失 → 静态界面",
          lambda: case("fallback-no-webview2", {"TABBIT_GUARD_NO_WEBVIEW2": "1"}, "webview2_missing"))
    _step(rows, "F3. 配置非法 JSON → 不崩、默认值继续跑",
          lambda: case("fallback-bad-config", {}, None, bad_config=True))
    _print_table(rows, "场景 F：异常兜底")
    return rows


# --------------------------------------------------------------- 场景 G/H 工具
def _z_index(hwnd: int) -> int:
    """窗口在 z 序里的位置（0 = 最上层）；-1 = 找不到。"""
    u = ctypes.windll.user32
    h = u.GetTopWindow(None)
    for i in range(30000):
        if not h:
            return -1
        if int(h) == int(hwnd):
            return i
        h = u.GetWindow(h, 2)  # GW_HWNDNEXT：向 z 序下层走
    return -1


def _is_topmost(hwnd: int) -> bool:
    import win32con
    import win32gui

    try:
        return bool(win32gui.GetWindowLong(int(hwnd), win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)
    except Exception:
        return False


def _hit_root(x: int, y: int) -> int:
    """这个屏幕坐标到底命中谁：返回命中窗口的顶层父窗口（与真实鼠标路由同一套规则）。"""
    u = ctypes.windll.user32
    h = u.WindowFromPoint(wt.POINT(int(x), int(y)))
    return int(u.GetAncestor(h, 2)) if h else 0  # 2 = GA_ROOT


def _post_click(hwnd: int, x: int, y: int) -> None:
    """窗口消息点击（本机合成鼠标被系统屏蔽时的替代路径）。"""
    u = ctypes.windll.user32
    lp = (int(y) << 16) | (int(x) & 0xFFFF)
    u.PostMessageW(hwnd, 0x0201, 1, lp)  # WM_LBUTTONDOWN
    time.sleep(0.06)
    u.PostMessageW(hwnd, 0x0202, 0, lp)  # WM_LBUTTONUP


def _wait_file(path: Path, timeout: float = 20) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        time.sleep(0.15)
    raise StepFail(f"等待文件超时：{path}")


def run_fullscreen_competitor(args) -> list[Row]:
    """场景 G：浏览器独占全屏（WS_POPUP + topmost + 铺满）时，打断层必须压在上面、按钮可点。"""
    data_dir, interval_sec, scale = _scenario_env("scenario-fullscreen", args)
    run_date = local_date()
    rows: list[Row] = []
    proc = comp = None
    info: dict = {}
    try:
        def g1():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date)
            _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            st = _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting",
                       timeout=15, desc="进入计时")
            return f"程序已启动，phase={st['machine']['phase']}，开始计时（面板/托盘先行，模拟真实使用）"

        _step(rows, "G1. 启动程序并进入计时", g1)

        def g2():
            nonlocal comp, info
            out = data_dir / "competitor.json"
            comp = subprocess.Popen([sys.executable, str(ROOT / "tools" / "fullscreen_competitor.py"),
                                     str(out)], cwd=str(ROOT))
            info = _wait_file(out)
            if not _is_topmost(info["hwnd"]):
                raise StepFail("模拟全屏窗口没有 topmost")
            vx, vy, vw, vh = virtual_screen()
            expect = [vx, vy, vx + vw, vy + vh]
            if list(info.get("rect") or []) != expect:
                raise StepFail(f"模拟窗口没铺满主屏：{info.get('rect')} 期望 {expect}")
            u = ctypes.windll.user32
            fg = False
            for _ in range(15):
                if int(u.GetForegroundWindow()) == int(info["hwnd"]):
                    fg = True
                    break
                time.sleep(0.2)
            if not fg:
                raise StepFail("模拟全屏窗口没拿到前台（无法模拟真实全屏视频）")
            # 它是“用户正在看”的窗口：打断时程序记下的前台也必须是它
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=interval_sec + 60,
                       desc="到点全屏打断")
            win = st["app"]["overlay_window"] or {}
            if st["app"]["backend"] != "web":
                raise StepFail(f"后端不是 web：{st['app']['backend']}")
            ov = int(win.get("hwnd") or 0)
            comp_hwnd = int(info["hwnd"])
            zi_ov, zi_comp = _z_index(ov), _z_index(comp_hwnd)
            if zi_ov < 0 or zi_comp < 0:
                raise StepFail(f"取不到 z 序：overlay={zi_ov} competitor={zi_comp}")
            want_top = bool(getattr(args, "topmost", False))
            if not want_top:
                # 默认不置顶：这是设计取舍——独占全屏（topmost）窗口会把提醒层盖住。
                # 这里如实记录遮挡事实，不替设计辩护；可感知性由人工/截图另判。
                if win.get("topmost"):
                    raise StepFail("默认配置下覆盖层不应带置顶标记")
                if zi_ov < zi_comp:
                    raise StepFail(f"非置顶覆盖层竟压过 topmost 全屏窗口（z 序异常）：overlay={zi_ov} comp={zi_comp}")
                try:
                    from capture_shots import grab_window

                    shot = ROOT / "docs" / "fullscreen-overlay-covered.png"
                    grab_window(comp_hwnd, shot)
                    shot_note = f"截图 {shot.stat().st_size} 字节（拍到的是浏览器，不是提醒层）"
                except Exception as exc:
                    shot_note = f"截图失败：{exc}"
                info["covered"] = True
                return (f"默认非置顶：overlay_z={zi_ov} > competitor_z={zi_comp}，"
                        f"提醒层被独占全屏窗口遮挡；{shot_note}")
            if zi_ov >= zi_comp:
                raise StepFail(f"覆盖层没有压在模拟全屏窗口之上：overlay z={zi_ov} competitor z={zi_comp}")
            if not win.get("topmost"):
                raise StepFail("覆盖层没有置顶标记")
            if int(ctypes.windll.user32.GetForegroundWindow()) != ov:
                raise StepFail("覆盖层没有抢到前台（按钮会点到下面的视频窗口）")
            time.sleep(1.2)  # 等每秒一次的置顶/抢焦点循环跑过一轮
            zi_ov2, zi_comp2 = _z_index(ov), _z_index(comp_hwnd)
            if zi_ov2 >= zi_comp2:
                raise StepFail(f"1.2s 后 z 序被反超：overlay={zi_ov2} competitor={zi_comp2}")
            try:
                from capture_shots import grab_window

                shot = ROOT / "docs" / "fullscreen-overlay.png"
                grab_window(ov, shot)
                shot_note = f"截图 {shot.stat().st_size} 字节"
            except Exception as exc:
                shot_note = f"截图失败：{exc}"
            return (f"overlay_z={zi_ov2} < competitor_z={zi_comp2}，topmost+前台已确认；{shot_note}")

        _step(rows, "G2. 独占全屏窗口在播时，打断层压在它之上（z 序/前台）", g2)

        def g3():
            st = _status(data_dir) or {}
            sel = '.pill[data-minutes="2"]'
            q = send_command(data_dir, {"cmd": "overlay_rect", "selector": sel}, timeout=6) or {}
            rect = q.get("rect")
            if not rect:
                raise StepFail(f"页面里找不到延长按钮 {sel}（{q}）")
            m = (send_command(data_dir, {"cmd": "overlay_metrics"}, timeout=6) or {}).get("metrics") or {}
            win_rect = m.get("rect") or []
            eff = m.get("effective_scale") or 1.0
            cx = float(win_rect[0]) + (float(rect["x"]) + float(rect["w"]) / 2) * eff
            cy = float(win_rect[1]) + (float(rect["y"]) + float(rect["h"]) / 2) * eff
            ov = int((st.get("app") or {}).get("overlay_window", {}).get("hwnd") or 0)
            hit = _hit_root(cx, cy)
            want_top = bool(getattr(args, "topmost", False))
            if not want_top:
                if hit == ov:
                    raise StepFail("非置顶层被全屏窗口遮挡时竟命中覆盖层（z 序异常）")
                send_command(data_dir, {"cmd": "overlay_click", "key": "extend:2"})
                st2 = _wait(data_dir, lambda s: s["today"]["extends"] >= 1 and s["app"]["overlay"] is False,
                            timeout=8, desc="控制通道点击“2 分钟”按钮")
                return (f"默认非置顶：坐标 ({cx:.0f},{cy:.0f}) 命中下层全屏窗口 {hit}，"
                        f"提醒层按钮不可点（如实记录，不替设计辩护）；"
                        f"控制通道延长仍生效 → extends={st2['today']['extends']}，phase={st2['machine']['phase']}")
            if hit != ov:
                raise StepFail(f"坐标 ({cx:.0f},{cy:.0f}) 命中的不是覆盖层：hit={hit} overlay={ov}"
                               f"（下面的全屏窗口会抢走点击）")
            comp_h = int(info["hwnd"])
            if hit == comp_h:
                raise StepFail("命中了下面的模拟全屏窗口")
            # 先试窗口消息点击；本机若屏蔽合成鼠标，退回页面内 DOM 点击（同一条按钮逻辑）
            _post_click(hit, cx - win_rect[0], cy - win_rect[1])
            if not _wait_soft(data_dir, lambda s: s["today"]["extends"] >= 1 and not s["app"]["overlay"], 4):
                send_command(data_dir, {"cmd": "overlay_click", "key": "extend:2"})
            st2 = _wait(data_dir, lambda s: s["today"]["extends"] >= 1 and s["app"]["overlay"] is False,
                        timeout=8, desc="点击“2 分钟”按钮")
            return (f"命中检测：({cx:.0f},{cy:.0f}) → 顶层窗口=覆盖层 {hit}（不是下层 {comp_h}），"
                    f"按钮生效 → extends={st2['today']['extends']}，phase={st2['machine']['phase']}")

        _step(rows, "G3. 按钮坐标命中覆盖层且可点", g3)

        def g4():
            u = ctypes.windll.user32
            comp_h = int(info["hwnd"])
            deadline = time.monotonic() + 5
            fg = 0
            while time.monotonic() < deadline:
                fg = int(u.GetForegroundWindow())
                if fg == comp_h:
                    break
                time.sleep(0.2)
            if fg != comp_h:
                import win32gui

                raise StepFail(f"打断结束后原全屏窗口没有回到前台：fg={fg}"
                               f"({win32gui.GetClassName(fg)}/{win32gui.GetWindowText(fg)!r}) 期望={comp_h}")
            if not _is_topmost(comp_h):
                raise StepFail("原全屏窗口丢了 topmost")
            import win32gui

            rect = list(win32gui.GetWindowRect(comp_h))
            vx, vy, vw, vh = virtual_screen()
            if rect != [vx, vy, vx + vw, vy + vh]:
                raise StepFail(f"原全屏窗口尺寸被改：{rect}")
            return f"原全屏窗口仍在：hwnd={comp_h} 前台=已恢复 rect={rect}"

        _step(rows, "G4. 打断结束后原全屏窗口仍在前台", g4)
    finally:
        send_command(data_dir, {"cmd": "shutdown_force"})
        for p in (proc, comp):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except Exception:
                    p.kill()
    _print_table(rows, "场景 G：独占全屏压盖")
    return rows


def run_mixed_dpi(args) -> list[Row]:
    """场景 H：双屏混合 DPI（主屏 960×540@96 + 副屏 960×1080@144，活跃点在副屏）。"""
    # 两块屏的矩形都落在真实桌面内（Windows 会把超过虚拟桌面的窗口夹回 1940×1100），
    # 这样不打补丁也能测“活跃屏判定 + 150% DPI + 不跨屏”。
    monitors = json.dumps([
        {"rect": [0, 0, 960, 540], "dpi": 96, "primary": True},
        {"rect": [960, 0, 1920, 1080], "dpi": 144},
    ])
    data_dir, interval_sec, scale = _scenario_env("scenario-mixeddpi", args, monitor="active")
    run_date = local_date()
    rows: list[Row] = []
    proc = other = None
    info: dict = {}
    env_extra = {
        "TABBIT_GUARD_MONITORS": monitors,
        "TABBIT_GUARD_ACTIVE_POINT": "1400,300",
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": "--force-device-scale-factor=1.5",
    }
    primary = [0, 0, 960, 540]
    secondary = [960, 0, 1920, 1080]
    try:
        def h1():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date, env_extra=env_extra)
            _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            return (f"假布局已注入：主屏 {primary}@96dpi、副屏 {secondary}@144dpi，"
                    f"活跃点固定 (1400,300) → 应落副屏")

        _step(rows, "H1. 注入双屏混合 DPI 布局并启动", h1)

        def h2():
            nonlocal other, info
            out = data_dir / "other.json"
            other = subprocess.Popen([
                sys.executable, str(ROOT / "tools" / "fullscreen_competitor.py"), str(out),
                "--rect", "60,60,720,400", "--title", "主屏其他窗口",
                "--topmost", "0", "--popup", "1",
            ], cwd=str(ROOT))
            info = _wait_file(out)
            import win32gui

            if not win32gui.IsWindowVisible(int(info["hwnd"])):
                raise StepFail("主屏参考窗口不可见")
            u = ctypes.windll.user32
            for _ in range(15):
                if int(u.GetForegroundWindow()) == int(info["hwnd"]):
                    break
                time.sleep(0.2)
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=interval_sec + 60,
                       desc="到点打断")
            win = st["app"]["overlay_window"] or {}
            if st["app"]["backend"] != "web":
                raise StepFail(f"后端不是 web：{st['app']['backend']}")
            rect = list(win.get("rect") or [])
            if rect != secondary:
                raise StepFail(f"覆盖层没落在活跃副屏：{rect} 期望 {secondary}")
            if not (rect[0] >= primary[2] or rect[2] <= primary[0]):
                raise StepFail(f"覆盖层与主屏重叠（跨屏撕裂）：{rect} vs 主屏 {primary}")
            m = (send_command(data_dir, {"cmd": "overlay_metrics"}, timeout=6) or {}).get("metrics") or {}
            eff = m.get("effective_scale")
            inner = m.get("innerWidth")
            if not eff or abs(float(eff) - 1.5) > 0.03:
                raise StepFail(f"副屏 150% DPI 没生效：effective_scale={eff}")
            expect_inner = (secondary[2] - secondary[0]) / 1.5
            # 页面在竖屏 640×720 下偶尔出现纵向滚动条（物理 15px ≈ CSS 10px），
            # innerWidth 会因此小 10–15；这里允许这点差异，物理宽/缩放仍是严格断言
            if inner and not (expect_inner - 16 <= float(inner) <= expect_inner + 2):
                raise StepFail(f"CSS 视口与 150% 缩放不符：innerWidth={inner} 期望≈{expect_inner:.1f}")
            want_top = bool(getattr(args, "topmost", False))
            if want_top and (not win.get("topmost") or not win.get("foreground")):
                raise StepFail("副屏覆盖层没有置顶/前台")
            if not want_top and win.get("topmost"):
                raise StepFail("默认配置下副屏覆盖层不应置顶")
            try:
                from capture_shots import grab_window

                time.sleep(1.5)  # 等首帧真正画出来
                shot = ROOT / "docs" / "mixed-dpi-overlay.png"
                grab_window(int(win["hwnd"]), shot)
                note = f"截图 {shot.stat().st_size} 字节"
            except Exception as exc:
                note = f"截图失败：{exc}"
            scroll = expect_inner - float(inner or expect_inner)
            return (f"覆盖层 rect={rect}（=副屏，与主屏零交集）；物理宽 {rect[2] - rect[0]}"
                    f" / CSS 宽 {inner}" + (f"（纵向滚动条占 {scroll:.0f}）" if scroll > 2 else "")
                    + f" / effective_scale={eff}；{note}")

        _step(rows, "H2. 覆盖层只落在活跃副屏、150% DPI 正确", h2)

        def h3():
            send_command(data_dir, {"cmd": "overlay_click", "key": "extend:2"})
            st = _wait(data_dir, lambda s: s["today"]["extends"] >= 1 and not s["app"]["overlay"],
                       timeout=8, desc="副屏覆盖层按钮点击")
            return f"副屏界面点击“2 分钟”→ extends={st['today']['extends']}，界面已收起"

        _step(rows, "H3. 副屏覆盖层按钮可点", h3)

        def h4():
            import win32gui

            other_h = int(info["hwnd"])
            if not win32gui.IsWindowVisible(other_h):
                raise StepFail("覆盖层关闭后主屏参考窗口消失了")
            if list(win32gui.GetWindowRect(other_h)) != info["rect"]:
                raise StepFail(f"主屏参考窗口被移动/改尺寸：{win32gui.GetWindowRect(other_h)} vs {info['rect']}")
            u = ctypes.windll.user32
            fg = 0
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                fg = int(u.GetForegroundWindow())
                if fg == other_h:
                    break
                time.sleep(0.2)
            if fg != other_h:
                raise StepFail(f"主屏参考窗口没有回到前台：fg={fg} 期望={other_h}")
            st = _status(data_dir) or {}
            if st["app"]["overlay"]:
                raise StepFail("覆盖层没有真正关闭")
            return f"主屏窗口仍在：hwnd={other_h} rect={info['rect']} 前台=已恢复"

        _step(rows, "H4. 关闭后主屏窗口不受影响", h4)
    finally:
        send_command(data_dir, {"cmd": "shutdown_force"})
        for p in (proc, other):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except Exception:
                    p.kill()
    _print_table(rows, "场景 H：双屏混合 DPI")
    return rows


def run_sleep_wake(args) -> list[Row]:
    """场景 I：休眠 → 唤醒 → 立刻打断；界面正常、休眠不计时、唤醒后不会连弹两次。"""
    data_dir, interval_sec, scale = _scenario_env("scenario-sleepwake", args)
    run_date = local_date()
    rows: list[Row] = []
    proc = None
    before: dict = {}
    try:
        def h1():
            nonlocal proc
            proc, _log = _spawn(data_dir, run_date)
            _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            st = _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting",
                       timeout=15, desc="进入计时")
            if not st["system"]["listener"]:
                raise StepFail("Win32 电源/锁屏监听没有启动")
            target = interval_sec * 0.85
            st = _wait(data_dir, lambda s: s["machine"]["since_break"] >= target,
                       timeout=interval_sec + 10, desc="计时到 85%")
            return f"已计时 {st['machine']['since_break']}s（{interval_sec:g}s 代表 20 分钟）"

        _step(rows, "I1. 启动并计时到 85%", h1)

        def h2():
            nonlocal before
            before = _status(data_dir) or {}
            send_command(data_dir, {"cmd": "power_event", "kind": "suspend"})
            st = _wait(data_dir, lambda s: s["system"]["suspended"], timeout=5, desc="休眠 → 暂停")
            t0 = st["machine"]["since_break"]
            time.sleep(4.5)
            st2 = _status(data_dir) or {}
            t1 = st2["machine"]["since_break"]
            if not st2["system"]["suspended"]:
                raise StepFail("休眠暂停状态丢失")
            if abs(t1 - t0) > 0.3:
                raise StepFail(f"休眠期间仍在计时：{t0}s → {t1}s")
            if st2["app"]["overlay"]:
                raise StepFail("休眠期间弹出了打断界面")
            return f"休眠 4.5s（≈5.6 分钟模拟时间）计时冻结在 {t0}s，未弹窗"

        _step(rows, "I2. 休眠期间暂停计时、不弹窗", h2)

        def h3():
            send_command(data_dir, {"cmd": "power_event", "kind": "resume"})
            _wait(data_dir, lambda s: not s["system"]["suspended"], timeout=5, desc="唤醒 → 继续")
            # 按需销毁后首次拉起 WebView2 是冷启动；异步创建不卡界，给足 45s（真机约 1–3s）
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=45, desc="唤醒后立刻打断")
            if st["app"]["backend"] != "web":
                raise StepFail(f"唤醒后的界面降级了：backend={st['app']['backend']}")
            # 唤醒后 Windows 会短暂拒绝前台切换（宿主每秒重申置顶/抢前台），给最多 5s 稳定
            st = _wait(data_dir,
                       lambda s: ((s["app"]["overlay_window"] or {}).get("topmost")
                                  and (s["app"]["overlay_window"] or {}).get("foreground")),
                       timeout=5, desc="唤醒后界面置顶/前台")
            win = st["app"]["overlay_window"] or {}
            vx, vy, vw, vh = virtual_screen()
            if list(win.get("rect") or []) != [vx, vy, vx + vw, vy + vh]:
                raise StepFail(f"唤醒后的界面没有铺满：{win.get('rect')}")
            if st["app"]["overlay_count"] != 1:
                raise StepFail(f"唤醒时重复弹窗：overlay_count={st['app']['overlay_count']}")
            if not win.get("topmost") or not win.get("foreground"):
                raise StepFail("唤醒后的界面没有置顶/前台")
            return (f"backend=web 全屏 rect={win.get('rect')} topmost+前台；"
                    f"唤醒后计时从 {before.get('machine', {}).get('since_break')}s 继续")

        _step(rows, "I3. 唤醒后首次打断界面正常（非降级）", h3)

        def h4():
            send_command(data_dir, {"cmd": "overlay_action", "key": "study"})
            st = _wait(data_dir, lambda s: not s["app"]["overlay"] and s["machine"]["phase"] == "counting",
                       timeout=10, desc="收起界面")
            ni = st["machine"]["next_interrupt_in"]
            five_min = 5 * 60.0 * scale
            if ni is None or ni < five_min * 0.95:
                raise StepFail(f"唤醒后 5 分钟内会再弹：next_interrupt_in={ni}s（应 ≥ {five_min:.1f}s）")
            time.sleep(5.0)  # = 5 分钟模拟时间
            st2 = _status(data_dir) or {}
            if st2["app"]["overlay"] or st2["app"]["overlay_count"] != 1:
                raise StepFail(f"唤醒后 5 分钟内又弹了：overlay={st2['app']['overlay']} "
                               f"count={st2['app']['overlay_count']}")
            evts = Store(data_dir).read_events(run_date)
            if not any(e.get("type") == "system_pause" and e.get("reason") == "suspend" for e in evts):
                raise StepFail("缺少 system_pause(suspend) 事件")
            if not any(e.get("type") == "system_resume" and e.get("reason") == "suspend" for e in evts):
                raise StepFail("缺少 system_resume 事件")
            return (f"下一轮 {ni:.1f}s（≥5 分钟模拟 {five_min:.1f}s）；再等 5.0s 无第二次弹窗，"
                    f"overlay_count 仍为 1")

        _step(rows, "I4. 唤醒后 5 分钟内不会连弹", h4)
    finally:
        send_command(data_dir, {"cmd": "shutdown_force"})
        _stop(proc)
    _print_table(rows, "场景 I：休眠唤醒")
    return rows


def run_first_run(args) -> list[Row]:
    """场景 J：全新用户第一次打开（没有 %APPDATA%\\TabbitGuard，没有任何历史数据）。

    用独立的 APPDATA 模拟“干净电脑”，走 exe/源码的默认数据目录，不传 --data-dir。
    """
    run_date = local_date()
    root = WORK / "first-run"
    shutil.rmtree(root, ignore_errors=True)
    appdata = root / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    data_dir = appdata / "TabbitGuard"
    log_path = root / "app.log"
    log = log_path.open("w", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("TABBIT_GUARD_DATA", "TABBIT_GUARD_HTML", "TABBIT_GUARD_NO_WEBVIEW2")}
    env.update({"APPDATA": str(appdata), "TABBIT_GUARD_FAKE_DATE": run_date})
    rows: list[Row] = []
    proc = None
    try:
        def start():
            nonlocal proc
            proc = subprocess.Popen(_entry_cmd(args, None), cwd=_entry_cwd(args),
                                    stdout=log, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", env=env)
            st = _wait(data_dir, lambda s: s and s.get("app"), timeout=35,
                       desc="首次启动（默认数据目录）")
            return (f"pid={proc.pid} 数据目录={data_dir} "
                    f"tick_age={st['app']['tick_age_ms']}ms")

        _step(rows, "J1. 全新 APPDATA 首次启动", start)

        def selfcheck():
            st = _status(data_dir) or {}
            sc = (st.get("app") or {}).get("selfcheck") or {}
            items = sc.get("items") or []
            keys = sorted(str(i.get("key")) for i in items)
            if sc.get("total") != 4 or keys != ["config", "font", "html", "webview2"]:
                raise StepFail(f"自检项不对：summary={sc.get('summary')} keys={keys}")
            evts = Store(data_dir).read_events(run_date)
            logs = [e for e in evts if e.get("type") == "selfcheck"]
            if not logs:
                raise StepFail("自检结果没有写进事件日志")
            detail = "；".join(f"{i['key']}={'OK' if i['ok'] else 'MISS ' + i.get('hint', '')}"
                                    for i in items)
            return f"{sc.get('summary')}｜{detail}｜日志 {len(logs)} 条"

        _step(rows, "J2. 四项自检 → 日志 + 状态行", selfcheck)

        def empty_day():
            st = _wait(data_dir, lambda s: s["today"]["watched_seconds"] == 0, timeout=3,
                       desc="空数据")
            t = st["today"]
            if t["interrupts"] or t["extends"] or not t["watched_text"]:
                raise StepFail(f"空数据日汇总不对：{t}")
            send_command(data_dir, {"cmd": "summary"})  # 打开今日汇总窗口
            time.sleep(1.0)
            st2 = _status(data_dir)
            if not st2 or not st2["app"]["running"]:
                raise StepFail("打开空数据的今日汇总后程序不在了")
            if st2["app"]["tick_age_ms"] > 3000:
                raise StepFail(f"打开汇总后主循环卡住：tick_age={st2['app']['tick_age_ms']}ms")
            from guard.dayview import build_dayview

            view = build_dayview(Store(data_dir), run_date)
            if view.has_data:
                raise StepFail(f"空数据 dayview 却认为有数据：{view}")
            return (f"今日 {t['watched_text']} / 打断 {t['interrupts']} / 延长 {t['extends']}；"
                    f"汇总窗口正常，dayview.has_data={view.has_data}")

        _step(rows, "J3. 空数据日汇总不崩", empty_day)

        def extend_once():
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            _wait(data_dir, lambda s: s["machine"]["phase"] == "counting", timeout=8,
                  desc="进入计时")
            send_command(data_dir, {"cmd": "interrupt"})
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=60, desc="首次打断")
            backend = st["app"]["backend"]
            send_command(data_dir, {"cmd": "overlay_click", "key": "extend:1"})
            ok = _wait_soft(data_dir, lambda s: not s["app"]["overlay"] and s["today"]["extends"] >= 1, 6)
            if not ok:
                send_command(data_dir, {"cmd": "overlay_action", "key": "extend:1"})
                ok = _wait_soft(data_dir, lambda s: not s["app"]["overlay"] and s["today"]["extends"] >= 1, 8)
            if not ok:
                raise StepFail("首次用户的延长没有生效")
            st = _status(data_dir) or {}
            if st["today"]["extends"] != 1 or st["today"]["extend_minutes"] != 1:
                raise StepFail(f"延长记录不对：{st['today']}")
            return f"后端={backend}，延长 1 分钟已记录并收起界面"

        _step(rows, "J4. 首次打断 + 谁能延长", extend_once)

        def gate_then_exit():
            send_command(data_dir, {"cmd": "quit"})
            st = _wait(data_dir, lambda s: s["app"]["gate"], timeout=12, desc="三问界面")
            if st["gate"]["complete"]:
                raise StepFail("还没答就允许退出了")
            for qid, val in (("q1", "yes"), ("q2", "yes"), ("q3", "no")):
                send_command(data_dir, {"cmd": "gate_click", "key": f"answer:{qid}:{val}"})
                _wait(data_dir, lambda s, q=qid, v=val: s["gate"]["answered"].get(q) == v,
                      timeout=5, desc=f"记录 {qid}={val}")
            send_command(data_dir, {"cmd": "gate_click", "key": "confirm_quit"})
            t0 = time.monotonic()
            while time.monotonic() - t0 < 30:
                if proc.poll() is not None:
                    return f"三个问题答完后进程退出（exit={proc.returncode}，{time.monotonic() - t0:.1f}s）"
                time.sleep(0.1)
            raise StepFail("答完三个问题后 30s 仍未退出")

        _step(rows, "J5. 三问才放行退出", gate_then_exit)

        def on_disk():
            recs = Store(data_dir).read_quiz(run_date)
            quiz = [r for r in recs if r.get("record") == "quiz"]
            if not quiz:
                raise StepFail("首次用户的三问答案没有落盘")
            evts = Store(data_dir).read_events(run_date)
            if not any(e.get("type") == "quit" for e in evts):
                raise StepFail("缺少 quit 事件")
            answers = [(r.get("q1"), r.get("q2"), r.get("q3")) for r in quiz]
            if answers[-1] != (True, True, False):
                raise StepFail(f"落盘答案不对：{answers[-1]}")
            if not data_dir.exists() or data_dir.parent != appdata:
                raise StepFail(f"默认数据目录位置不对：{data_dir}")
            return f"quiz JSONL {len(quiz)} 条，答案={answers[-1]}，quit 事件已写，数据在 {data_dir}"

        _step(rows, "J6. 首次运行的记录落盘", on_disk)
    except StepFail:
        pass
    finally:
        _stop(proc)
        log.close()
    _print_table(rows, "场景 J：新用户首次运行")
    return rows


def run_diagnostics(args) -> list[Row]:
    """场景 K：导出诊断包——截图取证、zip 必需项、假 token 真被剔除、缺项不整体失败。"""
    run_date = local_date()
    root = WORK / "diagnostics"
    shutil.rmtree(root, ignore_errors=True)
    data_dir = root / "data"
    out = root / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    fake_token = "sk-FAKE-0123456789abcdef"
    payload = Config().to_dict()
    payload["api_token"] = fake_token
    payload["nested_secrets"] = {"password": "hunter2", "keep": 1}
    payload["background_image"] = r"C:\Users\xx\Pictures\bg.png"
    (data_dir / "config.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    log_path = root / "app.log"
    log = log_path.open("w", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("TABBIT_GUARD_DATA", "TABBIT_GUARD_HTML", "TABBIT_GUARD_NO_WEBVIEW2")}
    env.update({"TABBIT_GUARD_FAKE_DATE": run_date})
    rows: list[Row] = []
    proc = None
    exported: dict = {}

    try:
        def start():
            nonlocal proc
            proc = subprocess.Popen(_entry_cmd(args, data_dir), cwd=_entry_cwd(args),
                                    stdout=log, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", env=env)
            st = _wait(data_dir, lambda s: s and s.get("app"), timeout=35, desc="诊断场景启动")
            return f"pid={proc.pid} 数据目录={data_dir}"

        _step(rows, "K1. 启动实例（配置里埋一个假 token）", start)

        def interrupt_shot():
            send_command(data_dir, {"cmd": "set_presence", "value": True})
            _wait(data_dir, lambda s: s["machine"]["phase"] == "counting", timeout=8, desc="进入计时")
            send_command(data_dir, {"cmd": "interrupt"})
            st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=60, desc="打断层")
            shot = data_dir / "last-interrupt.png"
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if shot.exists() and shot.stat().st_size >= 1000:
                    break
                time.sleep(0.2)
            if not shot.exists():
                raise StepFail("打断后没有生成 last-interrupt.png（截图取证失败）")
            size = shot.stat().st_size
            if size < 1000:
                raise StepFail(f"打断截图过小，疑似空白：{size} 字节")
            send_command(data_dir, {"cmd": "overlay_click", "key": "extend:1"})
            _wait_soft(data_dir, lambda s: not s["app"]["overlay"], 8)
            return f"后端={st['app']['backend']}，截图 {size:,} 字节"

        _step(rows, "K2. 打断时抓一张自己的画面", interrupt_shot)

        def export_via_app():
            send_command(data_dir, {"cmd": "export_diagnostics", "dir": str(out)})
            st = _wait(data_dir, lambda s: (s["app"].get("diagnostics") or {}).get("last_export"),
                       timeout=30, desc="诊断包导出")
            res = (st["app"]["diagnostics"] or {})["last_export"]
            path = Path(res["path"])
            if not path.exists():
                raise StepFail(f"状态里回了路径，但文件不存在：{path}")
            exported.update(res)
            return (f"路径={path}，{res['bytes']:,} 字节，"
                    f"缺失 {len(res.get('missing', []))} 项，剔除字段 {len(res.get('sanitized_removed', []))} 个")

        _step(rows, "K3. 托盘命令导出，界面状态回传路径", export_via_app)

        def contents():
            import zipfile

            path = Path(exported["path"])
            with zipfile.ZipFile(path) as zf:
                if zf.testzip() is not None:
                    raise StepFail("zip 里有损坏条目")
                names = zf.namelist()
                required = ("README.txt", "config.sanitized.json", "selfcheck.json",
                            "ui-version.json", "system.json")
                lacking = [n for n in required if n not in names]
                if lacking:
                    raise StepFail(f"zip 缺必需项：{lacking}")
                if "logs/guard.log" not in names or "events.jsonl" not in names:
                    raise StepFail(f"zip 缺日志/事件：{names}")
                if "screenshot-last-interrupt.png" not in names:
                    raise StepFail(f"zip 缺打断截图：{names}")
                readme = zf.read("README.txt").decode("utf-8")
                for phrase in ("本机自动生成", "给维护者看", "包内包含", "不联网"):
                    if phrase not in readme:
                        raise StepFail(f"README 少了三句话之一：{phrase}")
                config_text = zf.read("config.sanitized.json").decode("utf-8")
                if fake_token in config_text or "hunter2" in config_text:
                    raise StepFail("脱敏失败：假 token 还在 zip 里")
                parsed = json.loads(config_text)
                if parsed.get("background_image") != r"C:\Users\xx\Pictures\bg.png":
                    raise StepFail(f"路径字段被误删：{parsed.get('background_image')}")
                system = json.loads(zf.read("system.json").decode("utf-8"))
                if system["displays"]["count"] < 1 or not system["displays"]["monitors"]:
                    raise StepFail(f"系统信息缺显示器：{system['displays']}")
                if not system.get("webview2"):
                    raise StepFail("系统信息缺 WebView2 版本")
                ui = json.loads(zf.read("ui-version.json").decode("utf-8"))
                if not ui.get("sha256") or not ui.get("version"):
                    raise StepFail(f"界面版本/哈希缺失：{ui}")
                selfchk = json.loads(zf.read("selfcheck.json").decode("utf-8"))
                if selfchk.get("total") != 4:
                    raise StepFail(f"自检结果不对：{selfchk.get('summary')}")
                return (f"{len(names)} 项：{', '.join(names)}；脱敏剔除 "
                        f"{exported.get('sanitized_removed')}")

        _step(rows, "K4. zip 可打开、必需项齐全、假 token 已剔除", contents)

        def missing_items():
            import zipfile

            empty = root / "empty-data"
            empty.mkdir(parents=True, exist_ok=True)
            out2 = root / "empty-out"
            cmd = _entry_cmd(args, empty) + ["--export-diagnostics", str(out2)]
            r = subprocess.run(cmd, cwd=_entry_cwd(args), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=90, env=env)
            zips = sorted(out2.glob("TabbitGuard-diagnostics-*.zip"))
            if not zips:
                raise StepFail(f"空数据目录没能导出 zip（退出码 {r.returncode}）")
            with zipfile.ZipFile(zips[-1]) as zf:
                readme = zf.read("README.txt").decode("utf-8")
            if "缺失的项" not in readme or "logs/guard.log" not in readme:
                raise StepFail("README 没写明缺失项")
            return f"空目录也出了包：{zips[-1].name}，README 已写明缺失"

        _step(rows, "K5. 日志/事件/截图都不存在也不整体失败", missing_items)
    except StepFail:
        pass
    finally:
        _stop(proc)
        log.close()
    _print_table(rows, "场景 K：导出诊断包")
    return rows


def run_script_e2e(args) -> list[Row]:
    """场景 L：完整剧本（时间压缩下跑一遍，不真等 20 分钟）。

    剧本：启动 → 到点打断 → 界面上的 5 分钟应急 → 延长 1/2/3/4/5 各一次 → 到点再打断
    → 关闭被三问卡住 → 回答后退出 → 磁盘账本核对。
    顺带复验夹具：锁屏期间不打断、强杀重启不误打断、双击延长只记一次、退出流程中不再拉覆盖层。

    时间注入只落在本场景的 config.json：time_scale = 20/1200 → 1 分钟 = 1 秒，
    生产默认 20 分钟/5 分钟不变（L1 断言 + tests/test_config.py 守门单测）。
    所有断言都读状态/窗口/账本，不看日志字符串。
    """
    interval_sec = 20.0                 # 20 秒代表 20 分钟
    scale = interval_sec / (20 * 60.0)  # 1/60：1 分钟 = 1 秒，5 分钟 = 5 秒
    unit = 60.0 * scale
    data_dir = WORK / "scenario-script"
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    save_config(Config(interval_min=20.0, grace_min=5.0, time_scale=scale,
                       overlay_backend="web", overlay_monitor="all",
                       absent_end_sec=90).normalized(), data_dir / "config.json")
    run_date = local_date()
    rows: list[Row] = []
    proc = None
    fixture = None
    info: dict = {}

    def granted(events: list[dict], want: float, desc: str) -> None:
        """延长的“授权秒数”落盘（结构化事件，不是日志字符串）。"""
        got = float(events[-1].get("granted_seconds") or 0)
        if abs(got - want) > 0.35:
            raise StepFail(f"{desc} 授权的秒数不对：granted_seconds={got}s 期望≈{want:.1f}s")

    def verify_prev_extend() -> str:
        """用结构化事件核对“上一步延长了多久就再次打断”——精确到选择的那一档。"""
        ts0 = info.get("extend_ts")
        want = info.get("extend_want")
        if ts0 is None or want is None:
            return ""
        evs = [e for e in Store(data_dir).read_events(run_date) if e.get("type") == "interrupt"]
        later = [e for e in evs if float(e.get("epoch") or 0) >= float(ts0)]
        if not later:
            raise StepFail("延长后没有找到新的打断事件")
        gap = float(later[0]["epoch"]) - float(ts0)
        if abs(gap - float(want)) > 0.8:
            raise StepFail(f"延长 {want:.1f}s 后却 {gap:.2f}s 才打断（选择的时长没生效）")
        info["extend_ts"] = None
        info["extend_want"] = None
        return f"，距上次延长 {gap:.1f}s ≈ 选择 {want:.1f}s"

    def check_overlay(expect_count: int) -> str:
        """第 expect_count 次打断必须：铺满虚拟桌面 + 置顶 + 真拿到前台焦点。"""
        st = _wait(data_dir,
                   lambda s: s["app"]["overlay"] and s["app"]["overlay_count"] == expect_count,
                   timeout=55, desc=f"第 {expect_count} 次全屏打断出现")
        vx, vy, vw, vh = virtual_screen()
        expect = [vx, vy, vx + vw, vy + vh]
        win: dict = {}
        ok = False
        want_top = bool(getattr(args, "topmost", False))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            st2 = _status(data_dir) or st
            win = st2["app"]["overlay_window"] or {}
            fg_ok = foreground_hwnd() == int(win.get("hwnd") or 0) if want_top else True
            if (list(win.get("rect") or []) == expect
                    and bool(win.get("topmost")) == want_top and fg_ok):
                st = st2
                ok = True
                break
            time.sleep(0.2)
        if not ok:
            raise StepFail(
                f"覆盖层没有铺满/置顶状态不符：rect={win.get('rect')} 期望 {expect} "
                f"topmost={win.get('topmost')} 期望={want_top} fg={foreground_hwnd()} hwnd={win.get('hwnd')}")
        if st["today"]["interrupts"] != expect_count:
            raise StepFail(f"今日打断 {st['today']['interrupts']} 次，覆盖层已弹 {expect_count} 次（对不上）")
        hwnd = int(win.get("hwnd") or 0)
        info["hwnd"] = hwnd
        info["host_pid"] = st["app"].get("overlay_pid") or 0
        return (f"overlay#{expect_count} rect={win.get('rect')} topmost={int(bool(win.get('topmost')))} "
                f"前台={foreground_hwnd()} hwnd={hwnd} 今日打断={st['today']['interrupts']}")

    # ---------------------------------------------------------------- L1 启动
    def l1():
        nonlocal proc
        proc, _log = _spawn(data_dir, run_date)
        st = _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
        c = st["config"]
        if c["interval_min"] != 20.0 or c["grace_min"] != 5.0:
            raise StepFail(f"生产默认被改了：interval_min={c['interval_min']} grace_min={c['grace_min']}")
        if abs(c["interval_seconds"] - interval_sec) > 0.6 or abs(c["time_scale"] - scale) > 1e-6:
            raise StepFail(f"时间注入没生效：time_scale={c['time_scale']} interval_seconds={c['interval_seconds']}")
        return (f"pid={proc.pid}；生产语义仍是 20 分钟/5 分钟，本场景注入 "
                f"{interval_sec:g}s 代表 20 分钟（1 分钟 = {unit:g}s）")

    _step(rows, "L1. 启动（模拟打开 tabbit 前的程序）", l1)

    def l2():
        send_command(data_dir, {"cmd": "set_presence", "value": True})
        st = _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting",
                   timeout=12, desc="进入计时")
        remain = st["machine"]["next_interrupt_in"]
        if remain is None or not (interval_sec - 8 <= remain <= interval_sec + 0.2):
            raise StepFail(f"进入计时后的剩余时间不对：{remain}s")
        return f"phase=counting，{remain}s 后到点（窗口={st['presence']['windows']} 个）"

    _step(rows, "L2. 模拟打开 tabbit → 开始计时", l2)

    # ---------------------------------------------------- L3 锁屏不打断夹具
    def l3():
        st0 = _status(data_dir) or {}
        if not st0["system"]["listener"]:
            raise StepFail("Win32 电源/锁屏监听没有启动（system.listener=False）")
        send_command(data_dir, {"cmd": "power_event", "kind": "lock"})
        st1 = _wait(data_dir, lambda s: s["system"]["suspended"], timeout=4, desc="锁屏 → 暂停")
        t0 = st1["machine"]["since_break"]
        time.sleep(interval_sec + 2.0)  # 锁定时间超过一个完整间隔
        st2 = _status(data_dir) or {}
        if not st2["system"]["suspended"]:
            raise StepFail("锁屏暂停状态丢失")
        if st2["app"]["overlay"] or st2["app"]["overlay_count"] != 0:
            raise StepFail(f"锁屏期间弹了打断：overlay={st2['app']['overlay']} "
                           f"count={st2['app']['overlay_count']}")
        if abs(st2["machine"]["since_break"] - t0) > 0.4:
            raise StepFail(f"锁屏期间仍在计时：{t0}s → {st2['machine']['since_break']}s")
        evts = Store(data_dir).read_events(run_date)
        if not any(e.get("type") == "system_pause" for e in evts):
            raise StepFail("缺少 system_pause 事件")
        return f"锁屏 {interval_sec + 2:g}s（> 一个完整间隔），计时冻结在 {t0}s，未弹窗"

    _step(rows, "L3. 锁屏期间不打断（> 一个间隔）", l3)

    # ------------------------------------------------ L4 强杀重启不误打断
    def l4():
        nonlocal proc
        send_command(data_dir, {"cmd": "power_event", "kind": "unlock"})
        _wait(data_dir, lambda s: not s["system"]["suspended"], timeout=5, desc="解锁 → 继续")
        time.sleep(2.0)
        before = (_status(data_dir) or {})["machine"]["since_break"]
        proc.kill()  # 模拟断电：不走退出流程
        proc.wait(timeout=8)
        has_state = (data_dir / "state.json").exists()
        proc, _log = _spawn(data_dir, run_date)
        _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="断电后重新启动")
        send_command(data_dir, {"cmd": "set_presence", "value": True})
        _wait(data_dir, lambda s: s["presence"]["detected"] and s["machine"]["phase"] == "counting",
              timeout=8, desc="重启后恢复计时")
        time.sleep(3.0)
        st = _status(data_dir) or {}
        if st["app"]["overlay"] or st["app"]["overlay_count"] != 0:
            raise StepFail(f"重启 3s 内误打断：overlay={st['app']['overlay']} "
                           f"count={st['app']['overlay_count']}")
        resumed = st["machine"]["since_break"]
        if resumed > interval_sec + 1:
            raise StepFail(f"重启后计时异常（超过一个间隔）：{resumed}s")
        return (f"强杀前 {before}s，state.json={'有' if has_state else '无'}；"
                f"重启 3s 内无打断，计时从 {resumed}s 继续")

    _step(rows, "L4. 断电强杀 → 重启 3s 内不误打断", l4)

    # ------------------------------------------------------ L5 到点首次打断
    def l5():
        detail = check_overlay(1)
        st = _status(data_dir) or {}
        sb = st["machine"]["since_break"]
        if not (interval_sec - 2.5 <= sb <= interval_sec + 8):
            raise StepFail(f"首次打断没卡在 20 分钟（本场景 {interval_sec:g}s）：since_break={sb}s")
        return detail + f"，到点计时 {sb}s"

    _step(rows, "L5. 到点 → 全屏打断（全屏/置顶/夺焦点）", l5)

    # ------------------------------------------------ L6 界面上的 5 分钟应急
    def l6():
        # HTML 打断界面上的“5 分钟应急”就是 5 分钟那一颗按钮（tk 兜底才有单独的 grace 按钮）
        send_command(data_dir, {"cmd": "overlay_click", "key": "extend:5"})
        st = _wait(data_dir, lambda s: s["today"]["extends"] == 1, timeout=12,
                   desc="5 分钟应急 → 进入延长")
        left = st["machine"]["extra_left"]
        want = 5 * unit
        if st["machine"]["phase"] == "extend" and not (want - 0.8 <= left <= want + 0.2):
            raise StepFail(f"5 分钟应急没按选择生效：extra_left={left}s 期望≈{want:.1f}s")
        if st["today"]["extends"] != 1 or st["today"]["extend_minutes"] != 5:
            raise StepFail(f"应急没有写进今日账本：{st['today']}")
        ev = [e for e in Store(data_dir).read_events(run_date) if e.get("type") == "extend"]
        if len(ev) != 1 or int(ev[0].get("minutes", 0)) != 5:
            raise StepFail(f"应急事件不对：{ev[-1] if ev else None}")
        granted(ev, want, "5 分钟应急")
        info["extend_ts"] = float(ev[-1]["epoch"])
        info["extend_want"] = want
        return (f"5 分钟应急已写入状态：extra_left={left}s（≈{want:.1f}s），"
                f"extends=1/5 分钟，granted_seconds 已落盘")

    _step(rows, "L6. 打断界面上的 5 分钟应急", l6)

    # ------------------------------------- L7–L11 延长 1/2/3/4/5 各一次
    def make_extend_step(minutes: int, expect_index: int, minutes_total: int, double: bool):
        want = minutes * unit

        def run():
            head = check_overlay(expect_index)  # overlay #N = 第 N 次打断
            head += verify_prev_extend()        # 上一次延长选择的时长真的生效
            send_command(data_dir, {"cmd": "overlay_click", "key": f"extend:{minutes}"})
            if double:
                send_command(data_dir, {"cmd": "overlay_click", "key": f"extend:{minutes}"})
            st = _wait(data_dir, lambda s: s["today"]["extends"] == expect_index,
                       timeout=12, desc=f"延长 {minutes} 分钟 → 进入延长")
            left = st["machine"]["extra_left"]
            if st["machine"]["phase"] == "extend" and not (want - 0.8 <= left <= want + 0.2):
                raise StepFail(f"延长 {minutes} 分钟没按选择生效：extra_left={left}s 期望≈{want:.1f}s")
            if (st["today"]["extends"] != expect_index
                    or st["today"]["extend_minutes"] != minutes_total):
                raise StepFail(f"扩展账本不对：extends={st['today']['extends']} "
                               f"累计={st['today']['extend_minutes']} 分钟，"
                               f"期望 {expect_index}/{minutes_total}")
            ev = [e for e in Store(data_dir).read_events(run_date) if e.get("type") == "extend"]
            if len(ev) != expect_index or int(ev[-1].get("minutes") or 0) != minutes:
                raise StepFail(f"extend 事件数量/分钟数不对：{len(ev)} 条，最后一条 {ev[-1] if ev else None}")
            granted(ev, want, f"延长 {minutes} 分钟")
            info["extend_ts"] = float(ev[-1]["epoch"])
            info["extend_want"] = want
            recs = [r for r in Store(data_dir).read_quiz(run_date) if r.get("record") == "extend"]
            if len(recs) != expect_index:
                raise StepFail(f"quiz 账本延长记录 {len(recs)} 条，期望 {expect_index}")
            note = ""
            if double:
                dropped = [e for e in Store(data_dir).read_events(run_date)
                           if e.get("type") == "overlay_action_dropped"]
                if not dropped:
                    raise StepFail("双击延长：第二次点击没有被丢弃（缺 overlay_action_dropped）")
                if st["today"]["extends"] != expect_index:
                    raise StepFail(f"双击延长记了两次：extends={st['today']['extends']}")
                note = "；双击第二次点击已丢弃，只记一次"
            return (head + f"；延长 {minutes} 分钟：extra_left={left}s（≈{want:.1f}s），"
                    f"累计 {expect_index} 次/{minutes_total} 分钟，granted_seconds 已落盘{note}")

        return run

    for idx, minutes in enumerate((1, 2, 3, 4, 5)):
        _step(rows, f"L{7 + idx}. 延长 {minutes} 分钟（第 {idx + 2} 次延长）",
              make_extend_step(minutes, idx + 2, 5 + sum((1, 2, 3, 4, 5)[:idx + 1]),
                               double=(minutes == 5)))

    # ---------------------------------------------------- L12 到点再次打断
    def l12():
        detail = check_overlay(7)
        detail += verify_prev_extend()
        return detail + "（延长用完后再打断一次）"

    _step(rows, "L12. 到点 → 再次全屏打断", l12)

    # ------------------------------------------------- L13 三问真的阻塞退出
    def l13():
        st = _status(data_dir) or {}
        hwnd = int((st["app"]["overlay_window"] or {}).get("hwnd") or 0)
        if not hwnd:
            raise StepFail("覆盖层没有原生窗口句柄，无法验证 Alt+F4 拦截")
        before_count = st["app"]["overlay_count"]
        # 先模拟 Alt+F4（三问还没打开，宿主自己拦截原生关闭）
        ctypes.windll.user32.PostMessageW(wt.HWND(hwnd), WM_CLOSE, 0, 0)
        time.sleep(1.4)
        st_mid = _status(data_dir)
        if not st_mid or not st_mid["app"]["running"] or not st_mid["app"]["overlay"]:
            raise StepFail("Alt+F4 就把覆盖层/进程关掉了（原生关闭没有被拦住）")
        # 再点“关闭程序”打开三问，然后走旁路：无答案直接要求关闭
        send_command(data_dir, {"cmd": "overlay_click", "key": "quit"})
        time.sleep(1.0)
        send_command(data_dir, {"cmd": "overlay_action", "key": "quit"})
        time.sleep(1.2)
        st2 = _status(data_dir)
        if not st2 or not st2["app"]["running"]:
            raise StepFail("未答三问进程却退出了（三问没有阻塞退出）")
        if not st2["app"]["overlay"] or st2["app"]["overlay_count"] != before_count:
            raise StepFail(f"未答三问就把覆盖层收掉了：overlay={st2['app']['overlay']} "
                           f"count={st2['app']['overlay_count']}（应为 {before_count}）")
        evts = Store(data_dir).read_events(run_date)
        if any(e.get("type") == "quit" for e in evts):
            raise StepFail("未答三问却写了退出结算")
        blocked = [e for e in evts if e.get("type") == "close_blocked"]
        reasons = {e.get("reason") for e in blocked}
        if not {"native_window_close", "answers_missing"} <= reasons:
            raise StepFail(f"close_blocked 证据不足：{reasons}")
        return (f"Alt+F4 与旁路关闭都被拒：进程/覆盖层仍在（count={before_count}），"
                f"close_blocked={sorted(reasons)}，无 quit")

    _step(rows, "L13. 关闭程序 → 三问阻塞（不答无法退出）", l13)

    def l14():
        for key in ("quiz:yes", "quiz:next", "quiz:yes", "quiz:next", "quiz:no", "quiz:next"):
            send_command(data_dir, {"cmd": "overlay_click", "key": key})
            time.sleep(0.4)
        st = _wait(data_dir, lambda s: s["app"].get("quiz_answers"), timeout=10, desc="三问答案回传")
        a = st["app"]["quiz_answers"]
        if (a.get("q1"), a.get("q2"), a.get("q3")) != (True, True, False):
            raise StepFail(f"答案回传不对：{a}")
        recs = [r for r in Store(data_dir).read_quiz(run_date) if r.get("record") == "quiz"]
        if not recs or recs[-1].get("verdict") != "good":
            raise StepFail(f"三问结论没有落盘 good：{recs[-1] if recs else None}")
        return "答案=是/是/否 → verdict=good 已落盘"

    _step(rows, "L14. 依次回答三个问题", l14)

    def l15():
        send_command(data_dir, {"cmd": "overlay_click", "key": "quiz:really"})
        t0 = time.monotonic()
        deadline = t0 + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return f"答完三问后退出（exit={proc.returncode}，用时 {time.monotonic() - t0:.1f}s）"
            time.sleep(0.1)
        raise StepFail("答完三问后 25s 内进程没有退出")

    _step(rows, "L15. 记录并退出", l15)

    def l16():
        store = Store(data_dir)
        s = store.summary(run_date)
        evts = store.read_events(run_date)
        if s.interrupts != 7:
            raise StepFail(f"日汇总打断 {s.interrupts} 次，应为 7")
        if s.extends != 6 or s.extend_min != 20:
            raise StepFail(f"日汇总延长 {s.extends} 次/{s.extend_min} 分钟，应为 6/20")
        if len([e for e in evts if e.get("type") == "answer"]) != 3:
            raise StepFail("落盘答案不是 3 条")
        if len([e for e in evts if e.get("type") == "quit"]) != 1:
            raise StepFail("退出结算事件不是 1 条")
        recs = store.read_quiz(run_date)
        quizzes = [r for r in recs if r.get("record") == "quiz"]
        extends = [r for r in recs if r.get("record") == "extend"]
        if len(extends) != 6 or len(quizzes) != 1:
            raise StepFail(f"quiz 账本：延长 {len(extends)} 条/三问 {len(quizzes)} 条")
        if quizzes[0].get("verdict") != "good":
            raise StepFail(f"三问结论不是 good：{quizzes[0].get('verdict')}")
        w = s.watched_sec
        want = interval_sec + 20 * unit  # 20 分钟 + 累计延长 20 分钟
        if not (want - 6 <= w <= want + 7):
            raise StepFail(f"累计观看 {w}s，期望≈{want:.0f}s（20+20 分钟）")
        return (f"打断 7 / 延长 6 次共 20 分钟 / 答案 3 条 / 退出 1 条；"
                f"累计观看 {w:.1f}s ≈ {want:.0f}s")

    _step(rows, "L16. 磁盘账本（打断/延长/答案/退出/累计时长）", l16)

    def l17():
        if (data_dir / "instance.json").exists():
            raise StepFail("退出后 instance.json 还在（控制通道没有收尾）")
        hp = int(info.get("host_pid") or 0)
        if hp and _pid_alive(hp):
            raise StepFail(f"覆盖层宿主进程 {hp} 仍在（残留进程）")
        return f"进程已退出；instance.json 已删；覆盖层宿主 {hp or '无'} 已结束"

    _step(rows, "L17. 退出后无残留（进程/控制通道/宿主）", l17)

    # ------------------------------- L18 夹具：退出流程中不再拉覆盖层
    def l18():
        nonlocal fixture
        fdir = WORK / "scenario-script-fixture"
        shutil.rmtree(fdir, ignore_errors=True)
        fdir.mkdir(parents=True, exist_ok=True)
        save_config(Config(interval_min=20.0, grace_min=5.0, time_scale=scale,
                           overlay_backend="web", absent_end_sec=90).normalized(),
                    fdir / "config.json")
        fixture, _log = _spawn(fdir, run_date)
        _wait(fdir, lambda s: s and s.get("app"), timeout=25, desc="夹具实例启动")
        send_command(fdir, {"cmd": "set_presence", "value": True})
        _wait(fdir, lambda s: s["machine"]["phase"] == "counting", timeout=8, desc="夹具进入计时")
        send_command(fdir, {"cmd": "interrupt"})
        st = _wait(fdir, lambda s: s["app"]["overlay"], timeout=55, desc="夹具打断")
        base = st["app"]["overlay_count"]
        send_command(fdir, {"cmd": "quit"})  # 正常退出请求 → 三问界面
        st2 = _wait(fdir, lambda s: s["app"]["gate"], timeout=15, desc="退出流程（三问界面）")
        send_command(fdir, {"cmd": "interrupt"})
        send_command(fdir, {"cmd": "interrupt"})
        time.sleep(2.0)
        st3 = _status(fdir) or {}
        if st3["app"]["overlay"] or st3["app"]["overlay_count"] != st2["app"]["overlay_count"]:
            raise StepFail(f"退出流程中又拉了覆盖层：overlay={st3['app']['overlay']} "
                           f"count={st3['app']['overlay_count']}（进入退出前 {st2['app']['overlay_count']} 次）")
        if not st3["app"]["gate"]:
            raise StepFail("三问界面被覆盖层替换了")
        return (f"打断 {base} 次后进入三问（gate=True）；退出中连发 2 次 interrupt，"
                f"覆盖层计数仍为 {st3['app']['overlay_count']}")

    _step(rows, "L18. 退出流程中不再拉覆盖层", l18)

    if fixture is not None:
        send_command(WORK / "scenario-script-fixture", {"cmd": "shutdown_force"})
    _stop(fixture)
    _stop(proc)
    _print_table(rows, "场景 L：时间压缩剧本（20 秒代表 20 分钟）")
    return rows


def run_clock_jump(args) -> list[Row]:
    """场景 M：系统时钟跳变（真实事件：+10 小时 35 分 45 秒）不影响计时。

    断言行为：跳变后不立刻打断、已累计时长不变、今日统计不清零、跳变有事件记录；
    之后仍按单调时钟到点打断；负跳变同样只记录。生产默认时长不变，时间仍压缩到 20 秒。
    """
    interval_sec = 20.0
    scale = interval_sec / (20 * 60.0)
    unit = 60.0 * scale
    jump_sec = 10 * 3600 + 35 * 60 + 45  # 这台机器今天真实发生的跳变量
    data_dir = WORK / "scenario-clock"
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    save_config(Config(interval_min=20.0, grace_min=5.0, time_scale=scale,
                       overlay_backend="web", overlay_monitor="all",
                       absent_end_sec=90).normalized(), data_dir / "config.json")
    run_date = local_date()
    rows: list[Row] = []
    proc = None
    info: dict = {}

    def l1():
        nonlocal proc
        proc, _log = _spawn(data_dir, run_date)
        _wait(data_dir, lambda s: s and s.get("app"), timeout=25, desc="应用启动")
        send_command(data_dir, {"cmd": "set_presence", "value": True})
        st = _wait(data_dir, lambda s: s["machine"]["phase"] == "counting", timeout=10, desc="进入计时")
        time.sleep(6.0)
        st2 = _status(data_dir) or {}
        s0 = st2["machine"]["since_break"]
        if not (4.0 <= s0 <= 12.0):
            raise StepFail(f"计时 6s 后 since_break={s0}s（不对）")
        info["s0"] = s0
        return f"已累计 {s0}s，今日打断 {st2['today']['interrupts']} 次，尚无覆盖层"

    _step(rows, "M1. 启动并计时到约 6 秒", l1)

    def l2():
        send_command(data_dir, {"cmd": "clock_jump", "seconds": float(jump_sec)})
        time.sleep(1.3)
        st = _status(data_dir) or {}
        if st["app"]["overlay"] or st["app"]["overlay_count"] != 0:
            raise StepFail(f"墙钟跳变立刻触发了打断：overlay={st['app']['overlay']} "
                           f"count={st['app']['overlay_count']}")
        before = float(info["s0"])
        now_watched = st["machine"]["since_break"]
        if not (before + 0.6 <= now_watched <= before + 2.2):
            raise StepFail(f"跳变把已累计时长改了：{before}s → {now_watched}s")
        if st["today"]["interrupts"] != 0:
            raise StepFail(f"跳变把今日统计改了：interrupts={st['today']['interrupts']}")
        remain = st["machine"]["next_interrupt_in"]
        if remain is None or abs(float(remain) - (interval_sec - now_watched)) > 1.2:
            raise StepFail(f"跳变重置了倒计时：剩余 {remain}s（应≈{interval_sec - now_watched:.1f}s）")
        j = (st.get("clock") or {}).get("last_jump") or {}
        if j.get("direction") != "forward" or abs(float(j.get("delta_seconds") or 0) - jump_sec) > 2:
            raise StepFail(f"跳变没有被识别记录：{j}")
        evts = [e for e in Store(data_dir).read_events(run_date) if e.get("type") == "clock_jump"]
        if len(evts) != 1 or abs(float(evts[0].get("delta_seconds") or 0) - jump_sec) > 2:
            raise StepFail(f"clock_jump 事件不对：{evts}")
        return (f"+{jump_sec}s（10h35m45s）跳变：未打断，累计 {before}s → {now_watched}s，"
                f"clock_jump 事件已记，今日打断仍为 0")

    _step(rows, "M2. 注入 +10h35m45s 时钟跳变", l2)

    def l3():
        st = _wait(data_dir, lambda s: s["app"]["overlay"], timeout=interval_sec + 20,
                   desc="跳变后仍按单调时钟到点打断")
        sb = st["machine"]["since_break"]
        if not (interval_sec - 2.5 <= sb <= interval_sec + 5):
            raise StepFail(f"到点时间被跳变带偏：since_break={sb}s，期望≈{interval_sec:g}s")
        if st["app"]["overlay_count"] != 1 or st["today"]["interrupts"] != 1:
            raise StepFail(f"打断次数不对：count={st['app']['overlay_count']} "
                           f"today={st['today']['interrupts']}")
        return f"跳变后计时未受影响：到点 {sb}s 才打断（overlay#1）"

    _step(rows, "M3. 跳变不影响到点（仍按单调时钟打断）", l3)

    def l4():
        st0 = _status(data_dir) or {}
        count0 = st0["app"]["overlay_count"]
        send_command(data_dir, {"cmd": "clock_jump", "seconds": float(-jump_sec)})
        time.sleep(1.4)
        st = _status(data_dir) or {}
        if not st["app"]["overlay"] or st["app"]["overlay_count"] != count0:
            raise StepFail(f"负跳变改动了覆盖层：overlay={st['app']['overlay']} "
                           f"count={st['app']['overlay_count']}")
        if st["today"]["interrupts"] != 1:
            raise StepFail(f"负跳变改动了今日统计：{st['today']['interrupts']} 次")
        j = (st.get("clock") or {}).get("last_jump") or {}
        if j.get("direction") != "backward" or abs(float(j.get("delta_seconds") or 0) + jump_sec) > 2:
            raise StepFail(f"负跳变没有被识别记录：{j}")
        evts = [e for e in Store(data_dir).read_events(run_date) if e.get("type") == "clock_jump"]
        if len(evts) != 2:
            raise StepFail(f"clock_jump 事件应有 2 条，实际 {len(evts)}")
        return f"-{jump_sec}s 跳变：覆盖层与打断计数不变，事件累计 2 条"

    _step(rows, "M4. 注入负跳变（回到原时间）", l4)

    def l5():
        send_command(data_dir, {"cmd": "overlay_click", "key": "extend:1"})
        st = _wait(data_dir, lambda s: s["machine"]["phase"] == "extend" and s["machine"]["extra_left"] > 0,
                   timeout=10, desc="跳变后延长 1 分钟")
        left = st["machine"]["extra_left"]
        if not (unit - 0.8 <= left <= unit + 0.2):
            raise StepFail(f"延长 1 分钟没按选择生效：extra_left={left}s 期望≈{unit:.1f}s")
        if st["today"]["extends"] != 1 or st["today"]["extend_minutes"] != 1:
            raise StepFail(f"延长账本不对：{st['today']}")
        return f"延长 1 分钟生效：extra_left={left}s（≈{unit:.1f}s）"

    _step(rows, "M5. 跳变后延长 1 分钟仍按选择生效", l5)

    def l6():
        send_command(data_dir, {"cmd": "shutdown_force"})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return f"已退出（exit={proc.returncode}）"
            time.sleep(0.1)
        raise StepFail("20s 内没有退出")

    _step(rows, "M6. 关闭程序（无残留）", l6)

    _stop(proc)
    _print_table(rows, "场景 M：时钟跳变（+10h35m45s）容错")
    return rows


GATE_INSTANCE = "auth_instance.json"
# 验收固定值：假密码。故意三段拼接：好让“扫描明文”在仓库里真的命中 0 连续字节。
GATE_FAKE_PW = "test-only" "-not" "-real"
GATE_PROBE = "scanner-self-test-" "marker"   # 只用来证明扫描器不是空转，不是任何真实密码


def _pg_env(gate: Path, extra: dict | None = None) -> dict:
    drop = {"TABBIT_GUARD_DATA", "TABBIT_GUARD_GATE", "TABBIT_GUARD_FORCE_DEGRADE",
            "TABBIT_GUARD_LAUNCH_ARGS", "TABBIT_GUARD_AUTH_IDLE", "TABBIT_GUARD_FAKE_DATE"}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["TABBIT_GUARD_GATE"] = str(gate)
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def _pg_stats(exe: Path) -> dict:
    from guard.detect import exe_path as _exe_path
    from guard.detect import normalize_process_name, sample_processes

    target = os.path.normcase(str(Path(exe).resolve()))
    mine = []
    for p in sample_processes():
        if normalize_process_name(p.name) != "tabbitfake":
            continue
        path = p.exe or _exe_path(p.pid)
        if path and os.path.normcase(os.path.abspath(path)) == target:
            mine.append(p)
    pids = {p.pid for p in mine}
    roots = [p.pid for p in mine if p.parent not in pids]
    wins = 0
    for pid in pids:
        try:
            wins += visible_window_count_for_pid(pid)
        except Exception:
            pass
    return {"count": len(mine), "roots": len(roots), "windows": wins, "pids": sorted(pids)}


def _pg_guard_pid(data_dir: Path) -> int:
    try:
        return int(json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))["pid"])
    except Exception:
        return 0


def _pg_quiet(exe: Path, data_dir: Path) -> tuple[int, int, bool]:
    st = _pg_stats(exe)
    gpid = _pg_guard_pid(data_dir)
    return st["count"], st["windows"], bool(gpid and _pid_alive(gpid))


def _pg_kill(exe: Path, data_dir: Path) -> None:
    for pid in _pg_stats(exe)["pids"]:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    gpid = _pg_guard_pid(data_dir)
    if gpid and _pid_alive(gpid):
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(gpid)], capture_output=True)
    try:
        (data_dir / "instance.json").unlink()
    except Exception:
        pass
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and _pg_quiet(exe, data_dir) != (0, 0, False):
        time.sleep(0.2)


def _pg_build_fake(work: Path) -> Path:
    exe = work / "fake" / "TabbitFake" / "TabbitFake.exe"
    if exe.exists():
        return exe
    (work / "fake").mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--onedir",
           "--name", "TabbitFake", "--distpath", str(work / "fake"),
           "--workpath", str(work / "fakebuild"), "--specpath", str(work / "spec"),
           str(ROOT / "tools" / "fake_browser.py")]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=300,
                       encoding="utf-8", errors="replace")
    if not exe.exists():
        raise StepFail(f"替身浏览器构建失败：{(r.stderr or r.stdout or '')[-500:]}")
    return exe


def _pg_call(data_dir: Path, cmd: dict, timeout: float = 2.5, tries: int = 10) -> dict:
    from guard.ipc import send_command_file

    path = data_dir / GATE_INSTANCE
    last = None
    for _ in range(tries):
        last = send_command_file(path, cmd, timeout=timeout)
        if last is not None:
            return last
        time.sleep(0.25)
    raise StepFail(f"密码窗控制通道无响应：{cmd.get('cmd')}；最后={last}")


def _pg_wait_win(data_dir: Path, mode: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            st = _pg_call(data_dir, {"cmd": "auth_status"}, tries=2)
        except StepFail:
            st = None
        if st and st.get("mode") == mode and not st.get("done"):
            return st
        time.sleep(0.2)
    raise StepFail(f"等待密码窗超时（{timeout:.0f}s）：mode={mode}")


def _pg_wait_status(data_dir: Path, pred, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = _pg_call(data_dir, {"cmd": "auth_status"}, tries=2)
        try:
            if pred(last):
                return last
        except Exception:
            pass
        time.sleep(0.2)
    raise StepFail(f"等待密码窗状态超时：{timeout:.0f}s；最后={last}")


def _pg_input(data_dir: Path, field: int, text: str) -> None:
    _pg_call(data_dir, {"cmd": "auth_input", "field": field, "text": text})


def _pg_submit(data_dir: Path) -> None:
    _pg_call(data_dir, {"cmd": "auth_submit"})


def _pg_wait_count(exe: Path, at_least: int, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _pg_stats(exe)
        if st["count"] >= at_least:
            return st
        time.sleep(0.15)
    raise StepFail(f"等待浏览器进程超时（{timeout:.0f}s）：期望 ≥{at_least}，实际 {_pg_stats(exe)}")


def _pg_wait_windows(exe: Path, at_least: int, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _pg_stats(exe)
        if st["windows"] >= at_least:
            return st
        time.sleep(0.15)
    raise StepFail(f"等待可见窗口超时（{timeout:.0f}s）：期望 ≥{at_least}，实际 {_pg_stats(exe)}")


def _pg_wait_exit(proc, timeout: float) -> int:
    try:
        return int(proc.wait(timeout=timeout))
    except Exception:
        _stop(proc)
        raise StepFail(f"入口进程没有按时退出（{timeout:.0f}s）")


def run_password_gate(args) -> list[Row]:
    """场景 N：密码门禁——先验后拉、0 明文、进程数矩阵、慢启动不误杀、Shift 降级。"""
    from guard import gate_store

    work = WORK / "scenario-gate"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    data_dir = work / "data"
    data_dir.mkdir()
    gate = work / "gate" / "gate.dat"
    gate.parent.mkdir(parents=True, exist_ok=True)
    exe = _pg_build_fake(WORK)   # 替身只构建一次，跨轮复用
    cfg = Config(process_names=["tabbitfake"], browser_exe=str(exe), absent_end_sec=30)
    save_config(cfg.normalized(), data_dir / "config.json")
    rows: list[Row] = []
    log = (work / "entry.log").open("a", encoding="utf-8")
    launch_args = json.dumps(["--lifetime", "600"])

    def spawn(extra: dict | None = None):
        merged = {"TABBIT_GUARD_LAUNCH_ARGS": launch_args}
        merged.update(extra or {})
        env = _pg_env(gate, merged)
        if getattr(args, "exe", None):
            cmd = [str(args.exe), "--launch-browser", "--test-mode", "--data-dir", str(data_dir)]
        else:
            cmd = [sys.executable, "-u", str(ROOT / "run.py"), "--launch-browser", "--test-mode",
                   "--data-dir", str(data_dir)]
        return subprocess.Popen(cmd, cwd=_entry_cwd(args), env=env, stdout=log,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8")

    def s_setup_mismatch():
        p = spawn({"TABBIT_GUARD_AUTH_IDLE": "10"})
        try:
            _pg_wait_win(data_dir, "setup", 30)
            _pg_input(data_dir, 1, GATE_FAKE_PW)
            _pg_input(data_dir, 2, GATE_FAKE_PW + "x")
            _pg_submit(data_dir)
            st = _pg_wait_status(data_dir, lambda s: "不一致" in (s.get("message") or ""), 10)
            assert _pg_stats(exe)["count"] == 0, "密码没设好就不该有浏览器进程"
            assert not gate.exists(), "两次不一致不该写 gate.dat"
            _pg_call(data_dir, {"cmd": "auth_cancel"})
            _pg_wait_exit(p, 15)
            assert _pg_quiet(exe, data_dir) == (0, 0, False)
            return f"提示={st['message']}；浏览器 0 进程；gate.dat 未写入"
        finally:
            _pg_kill(exe, data_dir)

    def s_setup_ok():
        p = spawn()
        try:
            _pg_wait_win(data_dir, "setup", 30)
            _pg_input(data_dir, 1, GATE_FAKE_PW)
            _pg_input(data_dir, 2, GATE_FAKE_PW)
            _pg_submit(data_dir)
            _pg_wait_count(exe, 1, 40)
            _pg_wait_windows(exe, 1, 25)
            assert gate.exists(), "设置通过后应写出 gate.dat"
            ok, detail = gate_store.acl_check(gate)
            assert ok, f"ACL 未生效：{detail}"
            raw = gate.read_bytes()
            for enc in ("utf-8", "ascii", "utf-16-le"):
                assert GATE_FAKE_PW.encode(enc) not in raw, f"gate.dat 里出现了明文（{enc}）"
            assert _pg_guard_pid(data_dir) and _pid_alive(_pg_guard_pid(data_dir)), "正确密码后守门员应已就绪"
            _pg_wait_exit(p, 20)
            return f"gate.dat {len(raw)} 字节；ACL：{detail}；守门员 pid={_pg_guard_pid(data_dir)}"
        finally:
            _pg_kill(exe, data_dir)

    def s_scan_secrets():
        def run_scan(root: Path, data: Path | None, gate_dir: Path | None, needle: str,
                     extra=None) -> subprocess.CompletedProcess:
            cmd = [sys.executable, str(ROOT / "tools" / "scan_secrets.py"), "--root", str(root)]
            if data is not None:
                cmd += ["--data-dir", str(data)]
            if gate_dir is not None:
                cmd += ["--gate-dir", str(gate_dir)]
            cmd += list(extra or [])
            return subprocess.run(cmd, input=needle + "\n", capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", env=_pg_env(gate), cwd=str(ROOT),
                                  timeout=600)

        # 正控：扫描器必须能抓到“看得见的明文”，否则“命中 0”没有意义
        probe_dir = work / "scan-probe"
        shutil.rmtree(probe_dir, ignore_errors=True)
        probe_dir.mkdir(parents=True, exist_ok=True)
        (probe_dir / "planted.bin").write_bytes(b"..." + GATE_PROBE.encode("utf-8") + b"...")
        try:
            pos = run_scan(probe_dir, None, None, GATE_PROBE)
            assert pos.returncode == 1, f"正控没抓到明文（returncode={pos.returncode}）"
            assert "命中 1" in (pos.stdout or ""), (pos.stdout or "")[-400:]
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)

        extra = []
        sample_zip = ROOT / "docs" / "diagnostics-sample.zip"
        if sample_zip.exists():
            extra = ["--zip", str(sample_zip)]
        r = run_scan(ROOT, data_dir, gate.parent, GATE_FAKE_PW, extra)
        out = (r.stdout or "").strip().splitlines()
        assert r.returncode == 0, f"命中非 0：{(r.stdout or '')[-400:]}{(r.stderr or '')[-200:]}"
        assert any("命中 0" in line for line in out), (r.stdout or "")[-400:]
        return f"正控命中 1（证扫描器有效）；真实扫描 {out[0] if out else '命中 0'}"

    def s_wrong_one():
        p = spawn()
        try:
            _pg_wait_win(data_dir, "unlock", 30)
            _pg_input(data_dir, 1, "wrong-one")
            _pg_submit(data_dir)
            st = _pg_wait_status(data_dir, lambda s: s.get("message") == "再试一次", 10)
            assert st.get("fails") == 1, f"失败计数不对：{st}"
            assert _pg_quiet(exe, data_dir) == (0, 0, False), "输错不该拉起任何浏览器/守门员进程"
            time.sleep(5)
            assert _pg_quiet(exe, data_dir) == (0, 0, False), "5 秒后仍应 0 进程"
            _pg_call(data_dir, {"cmd": "auth_esc"})
            _pg_wait_exit(p, 15)
            time.sleep(1)
            assert _pg_quiet(exe, data_dir) == (0, 0, False), "Esc 之后仍应 0 进程"
            return "输错 1 次→“再试一次”；前后 0 进程（5 秒后仍 0）；Esc 后仍 0"
        finally:
            _pg_kill(exe, data_dir)

    def s_wrong_five():
        p = spawn()
        try:
            _pg_wait_win(data_dir, "unlock", 30)
            for i in range(5):
                _pg_input(data_dir, 1, f"bad-{i}")
                _pg_submit(data_dir)
            st = _pg_wait_status(data_dir, lambda s: s.get("cooling") is True, 15)
            assert st.get("cooldown_remaining", 0) >= 29, f"冷却时长不对：{st}"
            assert "还剩" not in (st.get("message") or ""), "不许显示剩余次数"
            assert _pg_quiet(exe, data_dir) == (0, 0, False)
            _pg_call(data_dir, {"cmd": "auth_cancel"})
            _pg_wait_exit(p, 15)
            return f"连错 5 次→冷却 {st['cooldown_remaining']}s；0 进程"
        finally:
            _pg_kill(exe, data_dir)

    def s_cooldown_cancel():
        p = spawn()
        try:
            _pg_wait_win(data_dir, "unlock", 30)
            for i in range(5):
                _pg_input(data_dir, 1, f"bad-{i}")
                _pg_submit(data_dir)
            _pg_wait_status(data_dir, lambda s: s.get("cooling") is True, 15)
            _pg_call(data_dir, {"cmd": "auth_cancel"})
            _pg_wait_exit(p, 15)
            assert _pg_quiet(exe, data_dir) == (0, 0, False)
            time.sleep(5)
            assert _pg_quiet(exe, data_dir) == (0, 0, False), "冷却中取消，5 秒后仍应 0"
            return "冷却中取消：入口退出，0 进程（5 秒后仍 0）"
        finally:
            _pg_kill(exe, data_dir)

    def s_slow_start():
        p = spawn({"TABBIT_GUARD_LAUNCH_ARGS": json.dumps(["--delay", "3", "--lifetime", "600"])})
        _pg_wait_win(data_dir, "unlock", 30)
        _pg_input(data_dir, 1, GATE_FAKE_PW)
        _pg_submit(data_dir)
        _pg_wait_count(exe, 1, 45)
        t_proc = time.monotonic()
        _pg_wait_windows(exe, 1, 25)
        t_win = time.monotonic()
        assert t_win - t_proc >= 2.0, f"窗口来得太快（{t_win - t_proc:.1f}s），无法证明慢启动不误杀"
        st = _wait(data_dir, lambda s: s["machine"]["phase"] == "counting", 25, "phase=counting")
        time.sleep(5)
        stats = _pg_stats(exe)
        assert stats["count"] >= 1 and stats["windows"] >= 1, f"慢启动被误杀：{stats}"
        assert st["presence"]["detected"] is True
        _pg_wait_exit(p, 20)
        return (f"正确密码→进程出现到窗口 {t_win - t_proc:.1f}s（人为拖慢 3s）；"
                f"5 秒后仍 {stats['count']} 进程 / {stats['windows']} 窗口；phase=counting")

    def s_already_open_guard_dead():
        """缺陷二实测：浏览器已开 + 守门员已死 → 仍要密码；通过后拉起守门员并推窗口到后台。"""
        _pg_kill(exe, data_dir)      # 先清干净：浏览器与守门员都 0
        direct = None
        try:
            direct = subprocess.Popen([str(exe), "--lifetime", "600"], cwd=str(exe.parent),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, close_fds=True,
                                      creationflags=0x00000008 | 0x00000200 | 0x08000000)
            _pg_wait_count(exe, 1, 25)
            _pg_wait_windows(exe, 1, 20)
            assert not _pg_quiet(exe, data_dir)[2], "前置条件不成立：守门员还活着"
            before = _pg_stats(exe)

            p = spawn()
            _pg_wait_win(data_dir, "unlock", 30)      # 旧行为这里不会弹窗（只置前）
            _pg_input(data_dir, 1, GATE_FAKE_PW)
            _pg_submit(data_dir)
            st = _wait(data_dir, lambda s: s["app"]["running"] and s["app"]["tick_age_ms"] < 5000,
                       30, "守门员心跳 tick_age_ms<5000")
            _pg_wait_windows(exe, 1, 15)
            code = _pg_wait_exit(p, 25)
            assert code == 0, f"入口退出码 {code}"
            after = _pg_stats(exe)
            assert after["roots"] == before["roots"], f"不应新增浏览器根进程：{before} -> {after}"
            deadline = time.monotonic() + 20
            st2 = None
            while time.monotonic() < deadline:
                try:
                    st2 = _pg_call(data_dir, {"cmd": "status"}, tries=2)
                except StepFail:
                    st2 = None
                if st2 and st2["presence"]["minimized"]:
                    break
                time.sleep(0.25)
            if not (st2 and st2["presence"]["minimized"]):
                raise StepFail(f"已有浏览器窗口最小化；最后 presence={json.dumps((st2 or {}).get('presence'), ensure_ascii=False)}")
            assert _pg_guard_pid(data_dir) and _pid_alive(_pg_guard_pid(data_dir)), "守门员应已拉起"
            return (f"已开(根进程 {before['roots']}) + 守门员已死 → 密码窗出现；"
                    f"密码通过后守门员 tick_age_ms={st['app']['tick_age_ms']}；"
                    f"浏览器窗口 minimized={st2['presence']['minimized']}（未新增、未关闭）")
        finally:
            if direct is not None:
                _stop(direct)
            _pg_kill(exe, data_dir)

    def s_idle_timeout():
        _pg_kill(exe, data_dir)
        p = spawn({"TABBIT_GUARD_AUTH_IDLE": "3"})
        try:
            _pg_wait_win(data_dir, "unlock", 30)
            code = _pg_wait_exit(p, 20)
            assert code == 0, f"空闲取消的退出码 {code}"
            assert _pg_quiet(exe, data_dir) == (0, 0, False)
            evs = Store(data_dir).read_events()
            assert any(e.get("type") == "gate_cancel" and e.get("reason") == "idle_timeout" for e in evs), \
                "应记录 gate_cancel{reason=idle_timeout}"
            return "空闲超时（生产 60s，验收缩短为 3s）→ 自动取消，0 进程，事件已记录"
        finally:
            _pg_kill(exe, data_dir)

    def s_cancel():
        p = spawn()
        try:
            _pg_wait_win(data_dir, "unlock", 30)
            _pg_call(data_dir, {"cmd": "auth_cancel"})
            code = _pg_wait_exit(p, 15)
            assert code == 0
            assert _pg_quiet(exe, data_dir) == (0, 0, False)
            time.sleep(5)
            assert _pg_quiet(exe, data_dir) == (0, 0, False), "取消 5 秒后仍应 0"
            return "取消：0 进程（5 秒后仍 0）"
        finally:
            _pg_kill(exe, data_dir)

    def s_degrade():
        _pg_kill(exe, data_dir)
        try:
            (data_dir / "instance.json").unlink()
        except Exception:
            pass
        p = spawn({"TABBIT_GUARD_FORCE_DEGRADE": "1"})
        try:
            _pg_wait_win(data_dir, "unlock", 30)
            _pg_input(data_dir, 1, "wrong-degrade")
            _pg_submit(data_dir)
            _pg_wait_status(data_dir, lambda s: s.get("message") == "再试一次", 10)
            assert _pg_stats(exe)["count"] == 0, "降级路也要验密码：错密码不许打开"
            _pg_input(data_dir, 1, GATE_FAKE_PW)
            _pg_submit(data_dir)
            _pg_wait_count(exe, 1, 25)
            _pg_wait_windows(exe, 1, 15)
            code = _pg_wait_exit(p, 20)
            assert code == 0
            assert not (data_dir / "instance.json").exists(), "降级路不该启动守门员"
            assert _pg_quiet(exe, data_dir)[2] is False
            return "Shift 降级：错密码 0 进程；正确密码后浏览器起来、守门员 0 进程"
        finally:
            _pg_kill(exe, data_dir)

    def s_proc_layer():
        _pg_kill(exe, data_dir)
        guard_proc, guard_log = _spawn(data_dir, local_date())
        direct = None
        try:
            _wait(data_dir, lambda s: s.get("machine") is not None, 30, "守门员启动")
            direct = subprocess.Popen([str(exe), "--lifetime", "120"], cwd=str(exe.parent),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, close_fds=True,
                                      creationflags=0x00000008 | 0x00000200 | 0x08000000)
            _pg_wait_count(exe, 1, 20)
            deadline = time.monotonic() + 8
            seen = False
            while time.monotonic() < deadline and not seen:
                seen = any(e.get("type") == "gate_bypass_seen" for e in Store(data_dir).read_events())
                time.sleep(0.3)
            assert seen, "绕过入口直开浏览器时，守门员应记 gate_bypass_seen"
            time.sleep(2)
            assert _pg_stats(exe)["count"] >= 1, "进程层不许杀进程（宁可漏杀）"
            return "直开浏览器：只记 gate_bypass_seen，浏览器进程未被杀"
        finally:
            if direct is not None:
                _stop(direct)
            _stop(guard_proc)
            guard_log.close()
            _pg_kill(exe, data_dir)

    try:
        _step(rows, "N1 设置窗：两次不一致→再试一次，0 进程", s_setup_mismatch)
        _step(rows, "N2 设置窗：写摘要 + ACL 生效 + 无明文", s_setup_ok)
        _step(rows, "N3 scan_secrets：仓库/日志/gate.dat 命中 0", s_scan_secrets)
        _step(rows, "N4 输错 1 次：0 进程，5 秒后仍 0", s_wrong_one)
        _step(rows, "N5 连错 5 次：冷却 30s，0 进程", s_wrong_five)
        _step(rows, "N6 冷却中取消：0 进程，5 秒后仍 0", s_cooldown_cancel)
        _step(rows, "N7 正确密码 + 慢启动 3s：不误杀", s_slow_start)
        _step(rows, "N8 已开+守门员已死：仍验密码、拉守门员、窗口推后台", s_already_open_guard_dead)
        _step(rows, "N9 空闲超时：自动取消，0 进程", s_idle_timeout)
        _step(rows, "N10 取消：0 进程，5 秒后仍 0", s_cancel)
        _step(rows, "N11 Shift 降级：验密码，守门员 0", s_degrade)
        _step(rows, "N12 进程层：只记 bypass、不杀进程", s_proc_layer)
    finally:
        _pg_kill(exe, data_dir)
        log.close()
        _print_table(rows, "场景N 密码门禁")
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Tabbit Guard 端到端验收")
    ap.add_argument("--rounds", type=int, default=3, help="连跑几轮（默认 3）")
    ap.add_argument("--interval", type=float, default=18.0, help="用多少秒代表 20 分钟（默认 18）")
    ap.add_argument("--backend", choices=["web", "tk"], default="web", help="全屏层后端")
    ap.add_argument("--reset", action="store_true", help="先清空验收工作目录")
    ap.add_argument("--keep", action="store_true", help="保留每轮的数据目录")
    ap.add_argument("--verbose", action="store_true", help="打印日志路径")
    ap.add_argument("--only", default="", help="只跑指定场景（逗号分隔，如 G,H）；指定后不跑主流程轮次")
    ap.add_argument("--exe", default="", help="用分发目录里的 TabbitGuard.exe 验收（不传则用源码）")
    ap.add_argument("--topmost", action="store_true",
                    help="以置顶模式验收（交付默认不置顶；不传则断言 Topmost=False）")
    args = ap.parse_args(argv)

    if args.exe and not Path(args.exe).exists():
        print(f"找不到 exe：{args.exe}")
        return 2
    global ARGS
    ARGS = args

    only = {s.strip().upper() for s in args.only.split(",") if s.strip()}
    if only:
        args.rounds = 0

    if args.reset or not args.keep:
        shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)

    all_ok = True
    summary_rows: list[Row] = []
    for i in range(1, args.rounds + 1):
        print(f"\n########## 第 {i}/{args.rounds} 轮 ##########")
        rows = run_round(i, args)
        _print_table(rows, f"第 {i} 轮结果")
        ok = all(r.ok for r in rows)
        all_ok = all_ok and ok
        summary_rows.append(Row(f"第 {i} 轮", ok, f"{sum(r.ok for r in rows)}/{len(rows)} 步通过", 0.0))

    if args.backend == "web":
        for key, runner, label in (("B", run_persuade, "场景B 劝阻"), ("C", run_kill9, "场景C 强杀"),
                                   ("D", run_dpi, "场景D 多屏/DPI"), ("E", run_interval_hot, "场景E 间隔热更新"),
                                   ("F", run_fallbacks, "场景F 异常兜底"),
                                   ("G", run_fullscreen_competitor, "场景G 独占全屏压盖"),
                                   ("H", run_mixed_dpi, "场景H 双屏混合DPI"),
                                   ("I", run_sleep_wake, "场景I 休眠唤醒"),
                                   ("J", run_first_run, "场景J 新用户首次运行"),
                                   ("K", run_diagnostics, "场景K 导出诊断包"),
                                   ("L", run_script_e2e, "场景L 时间压缩剧本"),
                                   ("M", run_clock_jump, "场景M 时钟跳变容错"),
                                   ("N", run_password_gate, "场景N 密码门禁")):
            if only and key not in only:
                continue
            print(f"\n########## {label} ##########")
            rows = runner(args)
            ok = all(r.ok for r in rows)
            all_ok = all_ok and ok
            summary_rows.append(Row(label, ok, f"{sum(r.ok for r in rows)}/{len(rows)} 步通过", 0.0))
    else:
        print("\n[跳过] 场景 B/C/D/E/F/G/H/I 依赖 WebView2 / HTML 层，tk 兜底后端用主流程第 6–8 步验证三问阻断")

    _print_table(summary_rows, "总览")
    print("\n验收结论:", "PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
