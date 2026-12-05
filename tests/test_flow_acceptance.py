"""短时集成用例：把「点我去学习 → 5 分钟内不可用」「6 分钟不报成 20 分钟」
「续期落记录且每周期最多 5 分钟」「开发者退出」「弹窗可关闭」跑成可复现的断言。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from guard import winutil
from guard.app import GuardApp
from guard.config import Config
from guard.machine import GuardMachine, MachineConfig, Phase
from guard.store import Store


class _Overlay:
    host_pid = 9001

    def __init__(self) -> None:
        self.closed = False
        self.specs: list[dict] = []

    def close(self) -> None:
        self.closed = True

    def drain_events(self) -> list[dict]:
        return []

    def update_spec(self, spec: dict) -> None:
        self.specs.append(spec)


def _machine() -> GuardMachine:
    """20 分钟 / 60 分钟窗口 / 10 分钟强制禁看 / 每周期 5 分钟续期额度，均为真实秒。"""
    return GuardMachine(MachineConfig(interval_sec=1200.0, window_sec=3600.0,
                                      absent_end_sec=90.0, lock_sec=600.0,
                                      cycle_cap_sec=300.0), now=0.0)


def _run(m: GuardMachine, seconds: float, present: bool = True, step: float = 1.0) -> None:
    t = m._now
    total = 0.0
    while total < seconds - 1e-9:
        dt = min(step, seconds - total)
        t += dt
        total += dt
        m.tick(t, present)


def _app(tmp_path: Path, dev_exit: bool = True) -> GuardApp:
    cfg = Config()
    cfg.dev_exit = dev_exit
    cfg = cfg.normalized()
    app = GuardApp(SimpleNamespace(after=lambda _ms, _fn: None), cfg, Store(tmp_path),
                   presence_source=object(), test_mode=True)
    app.machine = _machine()
    # 流程单测不渲染弹层（web 宿主是异步子进程）；需要时由用例自己替换
    app.show_lock = lambda: None
    return app


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _quiz_records(tmp_path: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted((tmp_path / "quiz").glob("*.jsonl")):
        out.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return out


@pytest.fixture
def no_windows(monkeypatch):
    calls = {"minimize": [], "restore": [], "foreground": []}
    monkeypatch.setattr(winutil, "window_alive", lambda hwnd: True)
    monkeypatch.setattr(winutil, "is_minimized", lambda hwnd: False)
    monkeypatch.setattr(winutil, "minimize_window", lambda hwnd: calls["minimize"].append(int(hwnd)) or True)
    monkeypatch.setattr(winutil, "restore_window", lambda hwnd: calls["restore"].append(int(hwnd)) or True)
    monkeypatch.setattr(winutil, "force_foreground", lambda hwnd: calls["foreground"].append(int(hwnd)) or True)
    return calls


def test_study_minimizes_browser_and_blocks_for_ten_minutes(tmp_path, no_windows):
    """点「我去学习」：浏览器最小化（不关）+ 600 秒内前台活跃也不计时。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    assert m.phase == Phase.INTERRUPT

    app.study_flow()

    assert no_windows["minimize"] == [555]          # 浏览器被推到后台，而不是关闭
    assert m.phase == Phase.LOCKED
    assert m.lock_left == pytest.approx(600, abs=0.5)
    assert m.session_watched == pytest.approx(1201, abs=1)   # 会话总时长保留，但不再增长

    # 锁定期内即使浏览器在前台、用户活跃，也一秒都不累计（倒计时按真实时间走）
    for t in range(1202, 1800):
        res = m.tick(float(t), True, blocked=True)
        assert res.watched_delta == 0.0
        assert m.phase == Phase.LOCKED
    assert m.session_watched == pytest.approx(1201, abs=1)

    # 599 秒后仍在锁定期；到第 600 秒自动结束休息 —— 但不会再自动放行
    res = m.tick(1801.0, True, blocked=True)
    assert "lock_end" in res.events
    assert m.phase == Phase.AWAIT_PICK
    # 休息结束、还没确认时长：浏览器继续保持最小化，一秒也不累计
    res = m.tick(1802.0, True)
    assert res.watched_delta == 0.0

    # 用户点开浏览器、确认“这次看多久”之后，才重新从 0 计时
    m.set_watch_limit(1800)
    assert m.phase == Phase.COUNTING
    res = m.tick(1803.0, True)
    assert res.watched_delta == pytest.approx(1.0, abs=0.2)


def test_interrupt_auto_starts_rest_after_20s(tmp_path):
    """打断页摆着不动 20 秒 → 自动开始休息（否则休息永远不开始）。"""
    app = _app(tmp_path)
    app.machine.tick(0.0, True)
    _run(app.machine, 1201)
    assert app.machine.phase == Phase.INTERRUPT
    app.overlay = object()
    app._overlay_kind = "interrupt"
    app._interrupt_shown_at = None
    app._maybe_auto_study(100.0)          # 记下“页面出现”的时刻
    assert app.machine.phase == Phase.INTERRUPT
    app._maybe_auto_study(119.0)          # 19 秒：还在宽限
    assert app.machine.phase == Phase.INTERRUPT
    app._maybe_auto_study(120.5)          # 20.5 秒：自动进入禁看
    assert app.machine.phase == Phase.LOCKED
    assert app.machine.lock_left > 500


def test_study_opens_lock_countdown_page(tmp_path):
    """禁看一开始就要把倒计时页摆出来（不能只在用户点开浏览器时才弹）。"""
    app = _app(tmp_path)
    app.machine.tick(0.0, True)
    _run(app.machine, 1201)
    opened = []
    app.show_lock = lambda: opened.append(1)
    app.study_flow()
    assert app.machine.phase == Phase.LOCKED
    assert opened == [1]



def test_six_minutes_is_not_reported_as_twenty(tmp_path):
    """只累计了 360 秒前台活跃时间：状态里就是 6 分钟，不打断、不虚报 20 分钟。"""
    app = _app(tmp_path)
    m = app.machine
    m.tick(0.0, True)
    _run(m, 360)

    status = app.status()["machine"]
    assert status["session_seconds"] == pytest.approx(360, abs=1)
    assert status["window_watched"] == pytest.approx(360, abs=1)
    assert status["phase"] == "counting"
    assert status["next_interrupt_in"] == pytest.approx(840, abs=2)
    assert _events(tmp_path) == []                  # 没有打断，也没有落任何打断记录


def test_lock_period_is_forced_and_rejects_renewal(tmp_path, no_windows):
    """强制休息：锁定期页面不给续期按钮，旧页面/连点发来的续期请求也一律拒绝。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    app.overlay = _Overlay()
    app._overlay_kind = "lock"

    assert app.lock_spec()["extendOptions"] == []

    app.on_overlay_action("extend_grace")
    app.on_overlay_action("extend:5")

    assert m.phase == Phase.LOCKED                       # 仍在强制休息
    assert m.lock_left > 590 and m.cycle_used == 0
    blocked = [e for e in _events(tmp_path) if e.get("type") == "renew_blocked"]
    assert len(blocked) == 2
    assert all(e["reason"] == "locked_forced" for e in blocked)
    assert not [e for e in _events(tmp_path) if e.get("type") == "renew"]


def test_extend_caps_at_five_minutes_per_cycle(tmp_path, no_windows):
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.overlay = _Overlay()
    app._overlay_kind = "interrupt"

    app.do_extend(5)                                 # 打断页延满 5 分钟
    assert m.phase == Phase.EXTEND
    assert m.cycle_used == pytest.approx(300)
    extends = [e for e in _events(tmp_path) if e.get("type") == "extend"]
    assert len(extends) == 1
    assert extends[0]["minutes"] == 5
    assert extends[0]["granted_seconds"] == pytest.approx(300)
    assert extends[0]["cycle_used"] == pytest.approx(300)
    assert "at" in extends[0]

    # 5 分钟延长用完 → 直接进入 10 分钟强制休息（不再给“再续 5 分钟”）
    t = m._now
    got = None
    for _ in range(300):
        t += 1.0
        got = m.tick(t, True)
    assert "lock_begin" in got.events
    assert m.phase == Phase.LOCKED
    assert m.lock_kind == "full"
    assert m.lock_left == pytest.approx(600, abs=0.5)
    assert m.cycle_used == pytest.approx(300)

    # 强制休息中的续期请求一律拒绝（旧页面/连点都不能缩短这 10 分钟）
    app.overlay = _Overlay()
    app._overlay_kind = "lock"
    app.on_overlay_action("extend:5")
    assert m.phase == Phase.LOCKED and m.lock_left > 590
    blocked = [e for e in _events(tmp_path) if e.get("type") == "renew_blocked"]
    assert len(blocked) == 1
    assert blocked[0]["reason"] == "locked_forced"
    assert not [e for e in _events(tmp_path) if e.get("type") == "extend_denied"]
    assert m.state_code() == "LOCK"


def test_lock_spec_has_no_extension_entry(tmp_path):
    app = _app(tmp_path)
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    m.cycle_used = 240.0                             # 就算本周期还有额度，也不给续期
    spec = app.lock_spec()
    assert spec["mode"] == "lock"
    assert spec["title"] == "现在还不能看"
    assert spec["extendOptions"] == []
    assert spec["remainingSeconds"] == pytest.approx(m.lock_left, abs=0.1)
    assert "devExit" not in spec                    # 界面上不再有开发者退出按钮
    assert spec["state"] == "LOCK"


def test_dismiss_lock_layer_keeps_browser_locked(tmp_path, no_windows):
    """锁定期点叉：层真的关了，但浏览器继续最小化、倒计时照走（不是放行）。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    ov = _Overlay()
    app.overlay = ov
    app._overlay_kind = "lock"

    app.dismiss_overlay("x")

    assert ov.closed is True
    assert app.overlay is None
    assert m.phase == Phase.LOCKED
    assert m.lock_left > 0
    # 刚「我去学习」已经最小化过：这里再 minimize 一次是多余的（重复最小化会被用户
    # 看成“不停抢窗口”），所以第二次跳过，只保证浏览器仍是锁着的最小化状态。
    assert no_windows["minimize"] == [555]
    assert any(e.get("type") == "browser_minimize_skipped" for e in _events(tmp_path))
    assert any(e.get("type") == "dismiss" and e.get("mode") == "lock" for e in _events(tmp_path))


def test_dismiss_interrupt_layer_does_not_grant_access(tmp_path, no_windows):
    """打断页点叉同样不能直接放行：按“我去学习”处理（最小化 + 5 分钟锁定）。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.overlay = _Overlay()
    app._overlay_kind = "interrupt"

    app.dismiss_overlay("esc")

    assert m.phase == Phase.LOCKED
    assert no_windows["minimize"] == [555]
    assert any(e.get("type") == "dismiss" and e.get("mode") == "interrupt" for e in _events(tmp_path))
    assert any(e.get("type") == "study" for e in _events(tmp_path))


def test_dev_exit_logs_state_and_restores_browser(tmp_path, no_windows):
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    app.overlay = _Overlay()
    app._overlay_kind = "lock"
    finished: list = []
    app.finish_quit = lambda reason=None: finished.append(reason)

    app.dev_exit("button")

    from guard.cooldown import ExitReason
    assert finished == [ExitReason.DEV]
    dev = [e for e in _events(tmp_path) if e.get("type") == "dev_exit"]
    assert len(dev) == 1
    assert dev[0]["state"] == "LOCK"
    assert dev[0]["phase"] == "locked"
    assert no_windows["restore"] == [555] and no_windows["foreground"] == [555]


def test_dev_exit_switch_off_does_nothing(tmp_path, no_windows):
    app = _app(tmp_path, dev_exit=False)
    app._prev_foreground = 555
    app.machine.tick(0.0, True)
    finished: list[int] = []
    app.finish_quit = lambda reason=None: finished.append(1)

    app.dev_exit("button")

    assert finished == []
    assert no_windows["restore"] == []
    assert any(e.get("type") == "dev_exit_ignored" for e in _events(tmp_path))
    assert app.status()["config"]["dev_exit"] is False


def test_lock_reentry_uses_same_criteria_as_timer(tmp_path):
    """禁止查看的自动干预闸门：计时层说“没在看”就不弹，说“在看”就弹（同一口径）。"""
    from guard.detect import Presence

    app = _app(tmp_path)
    m = app.machine
    m.session_active = True
    m.phase = Phase.LOCKED
    m.lock_left = 120.0
    fg = Presence(detected=True, has_window=True, foreground=True, active=True, counts=True)
    app._count_ready = True

    assert app._lock_reentry_allowed(0.0, fg) is True
    app._lock_reentry_at = 10.0
    assert app._lock_reentry_allowed(12.0, fg) is False      # 刚弹过：5 秒冷却
    assert app._lock_reentry_allowed(15.0, fg) is True
    app._lock_reentry_at = 0.0
    m.lock_left = 0.0
    assert app._lock_reentry_allowed(20.0, fg) is False      # 已到期：不再干预
    m.lock_left = 120.0
    # 计时层没在计时（去抖后的 _count_ready=False）→ 拦截层也不弹，不再各算一套
    app._count_ready = False
    assert app._lock_reentry_allowed(20.0, Presence(detected=True, has_window=True,
                                                    foreground=True, active=True)) is False
    # 反向也要一致：原始判据已经变 False（例如刚最小化）而去抖值还残留上一秒的 True → 不弹
    app._count_ready = True
    assert app._lock_reentry_allowed(20.0, Presence(detected=True, has_window=True,
                                                    all_minimized=True, foreground=False)) is False
    # 计时层在计时：被遮挡（count_when_unfocused=True）也弹
    app._count_ready = True
    assert app._lock_reentry_allowed(20.0, Presence(detected=True, has_window=True,
                                                    foreground=False, active=True,
                                                    counts=True)) is True
    # 计时层在计时：最小化（count_when_minimized=True）也弹
    assert app._lock_reentry_allowed(20.0, Presence(detected=True, has_window=True,
                                                    all_minimized=True, foreground=True,
                                                    active=True, counts=True)) is True
    # 浏览器进程/窗口都没了：prod 的 foreground 默认 True，也绝不弹（防反复抢窗口）
    assert app._lock_reentry_allowed(20.0, Presence(reason="进程不存在", foreground=True,
                                                    counts=True)) is False
    app.gate_open = True
    assert app._lock_reentry_allowed(20.0, fg) is False      # 三问界面开着：不叠层
    app.gate_open = False
    assert app._lock_reentry_allowed(20.0, fg) is True


def test_restore_entry_reopens_lock_page_without_unlocking(tmp_path, monkeypatch):
    """托盘恢复入口：把锁屏页拿回来，但不改阶段、不放行、不重复记打断。"""
    app = _app(tmp_path)
    calls: list = []
    monkeypatch.setattr(app, "show_lock", lambda: calls.append("lock"))
    monkeypatch.setattr(app, "_notify", lambda title, message: calls.append(("notify", title)))
    app.machine.session_active = True
    app.machine.phase = Phase.LOCKED
    app.machine.lock_left = 245.0

    app.show_current_overlay()

    assert calls[0] == "lock"
    assert app.machine.phase == Phase.LOCKED and app.machine.lock_left == 245.0
    assert any(isinstance(c, tuple) and "继续" in c[1] for c in calls)

    calls.clear()
    app.machine.lock_left = 0.0
    app.show_current_overlay()
    assert "lock" not in calls


def test_minimize_browser_skips_when_already_minimized(tmp_path, no_windows, monkeypatch):
    """浏览器已经最小化：不再重复调用 minimize（否则像失控的抢窗口循环）。"""
    app = _app(tmp_path)
    app.machine.phase = Phase.LOCKED
    app._browser_hwnd = lambda: 555
    monkeypatch.setattr(winutil, "is_minimized", lambda hwnd: True)

    assert app._minimize_browser("dismiss_x") is True
    assert no_windows["minimize"] == []
    assert any(e.get("type") == "browser_minimize_skipped" and e.get("why") == "already_iconic"
               for e in _events(tmp_path))


def test_lock_end_keeps_browser_minimized(tmp_path, no_windows):
    """10 分钟强制休息结束：浏览器**继续保持最小化**，等用户点开时再问时长。"""
    app = _app(tmp_path)
    app._prev_foreground = 555
    m = app.machine
    m.tick(0.0, True)
    _run(m, 1201)
    app.study_flow()
    assert no_windows["minimize"] == [555]
    app.overlay = None                                # 用户把倒计时页收起了
    app._overlay_kind = ""

    _run(m, 600)                                      # 走完 10 分钟强制休息
    assert m.phase == Phase.AWAIT_PICK
    app._finish_lock_period()

    # 不还原、不抢前台：浏览器就留在任务栏里
    assert no_windows["restore"] == []
    assert no_windows["foreground"] == []
    # 压制仍然生效，用户点开它会被再次压回去并询问时长
    assert app._suppression_active() is True
    assert app._suppressed_hwnds == [555]
    end = [e for e in _events(tmp_path) if e.get("type") == "lock_end"]
    assert end and end[-1]["restored"] == 0 and end[-1]["kept_minimized"] is True


def test_no_minimize_after_lock_released(tmp_path, no_windows):
    """禁看期结束后：残留的最小化调用与压制扫描都不许再把浏览器按回任务栏。"""
    app = _app(tmp_path)
    app._browser_hwnd = lambda: 555
    app.machine.phase = Phase.COUNTING
    app.machine.session_active = True

    assert app._minimize_browser("late_event") is False
    app._suppress_scan()
    app._suppress_tick()

    assert no_windows["minimize"] == []
    assert any(e.get("type") == "browser_minimize_skipped" and e.get("why") == "phase_released"
               for e in _events(tmp_path))


def test_await_pick_minimizes_and_asks_when_user_opens_browser(tmp_path, no_windows, monkeypatch):
    """休息结束仍在 await_pick：用户点开浏览器 → 压回任务栏并问“这次看多久”。"""
    from guard.detect import Presence

    app = _app(tmp_path)
    app._prev_foreground = 555
    app.machine.phase = Phase.AWAIT_PICK
    asked: list[int] = []
    monkeypatch.setattr(app, "_ask_watch_minutes", lambda: asked.append(1))

    # 浏览器不在前台：不打扰、不弹窗
    app._maybe_ask_minutes(100.0, Presence(detected=True, has_window=True, foreground=False))
    assert asked == [] and no_windows["minimize"] == []

    app._maybe_ask_minutes(101.0, Presence(detected=True, has_window=True, foreground=True))
    assert asked == [1]
    assert no_windows["minimize"] == [555]          # 先压回任务栏，再问

    # 已经在问：不叠第二个选择窗
    app._pick_win = object()
    app._maybe_ask_minutes(102.0, Presence(detected=True, has_window=True, foreground=True))
    assert asked == [1]
    app._pick_win = None

    # 取消后 2.5 秒内不重复弹
    app._pick_next_at = 250.0
    app._maybe_ask_minutes(201.0, Presence(detected=True, has_window=True, foreground=True))
    assert asked == [1]
    app._maybe_ask_minutes(251.0, Presence(detected=True, has_window=True, foreground=True))
    assert asked == [1, 1]

    # 启动自动询问：浏览器没开也要问（规则 1）
    app._pick_next_at = 0.0
    app._maybe_ask_minutes(300.0, Presence(), boot=True)
    assert asked == [1, 1, 1]

    # 压制扫描抓到“用户刚点开浏览器”：不依赖 presence 前台判据也要问
    app._maybe_ask_minutes(400.0, Presence(), opened=True)
    assert asked == [1, 1, 1, 1]


def test_pick_ok_starts_counting_and_restores_browser(tmp_path, no_windows):
    app = _app(tmp_path)
    app._prev_foreground = 555
    app.machine.phase = Phase.AWAIT_PICK
    app.machine.session_active = False

    app._on_pick_done({"result": "ok", "minutes": 30})

    m = app.machine
    assert m.phase == Phase.COUNTING and m.session_active is True
    assert m.cfg.interval_sec == pytest.approx(1800)
    assert app.cfg.interval_min == pytest.approx(30)
    assert no_windows["restore"] == [555] and no_windows["foreground"] == [555]
    assert app._suppression_active() is False
    assert app._pick_win is None
    ev = [e for e in _events(tmp_path) if e.get("type") == "watch_limit"]
    assert ev and ev[-1]["minutes"] == 30 and ev[-1]["source"] == "guard_pick"


def _restore_app(tmp_path) -> GuardApp:
    return GuardApp(SimpleNamespace(after=lambda _ms, _fn: None), Config(), Store(tmp_path),
                    presence_source=object(), test_mode=True)


def test_restore_reads_session_from_machine_subtree(tmp_path):
    """state_blob 的 session_active 在 machine 里：重启必须恢复本轮预算，而不是清零。"""
    st = Store(tmp_path)
    st.save_state({
        "saved_epoch": time.time(),
        "machine": {"phase": "counting", "session_active": True, "watched": 420.0,
                    "session_watched": 420.0, "watch_log": [[0.0, 420.0]],
                    "watch_limit_sec": 1800.0},
        "quit_at": 0.0, "quit_reason": "",
    })
    app = _restore_app(tmp_path)
    assert app.machine.phase == Phase.COUNTING
    assert app.machine.session_active is True
    assert app.machine.watched == pytest.approx(420.0)
    assert app.machine.remaining_watch_sec() == pytest.approx(1380.0)
    # 上一个进程的 monotonic 坐标不可复用：诊断账本清空，避免算出负区间/回填。
    assert app.machine.watch_log == []


def test_restore_keeps_lock_even_without_session_and_ignores_stale_snapshot(tmp_path):
    st = Store(tmp_path)
    st.save_state({
        "saved_epoch": time.time(),
        "machine": {"phase": "locked", "lock_kind": "full", "session_active": False,
                    "lock_left": 200.0, "watch_limit_sec": 1800.0},
    })
    app = _restore_app(tmp_path)
    assert app.machine.phase == Phase.LOCKED
    assert app.machine.lock_left == pytest.approx(200.0)

    stale = Store(tmp_path)
    stale.save_state({
        "saved_epoch": time.time() - 3600,
        "machine": {"phase": "counting", "session_active": True, "watched": 600.0},
    })
    app2 = _restore_app(tmp_path)
    assert app2.machine.phase == Phase.AWAIT_PICK
    assert app2.machine.watched == 0.0


def test_watch_limit_command_cannot_break_lock(tmp_path):
    app = _app(tmp_path)
    app.machine.phase = Phase.LOCKED
    app.machine.lock_left = 300.0
    res = GuardApp._handle_command(app, {"cmd": "set_watch_limit", "minutes": 30})
    assert res["ok"] is False
    assert app.machine.phase == Phase.LOCKED
    assert app.machine.lock_left == pytest.approx(300.0)
    assert any(e.get("type") == "watch_limit_refused" for e in _events(tmp_path))


def test_cancel_quit_restores_lock_page_not_interrupt(tmp_path, monkeypatch):
    app = _app(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(app, "show_lock", lambda: calls.append("lock"))
    monkeypatch.setattr(app, "show_interrupt", lambda: calls.append("interrupt"))
    app.gate_window = _Overlay()
    app.gate_open = True
    app._gate_return_to_overlay = True
    app._gate_return_kind = "lock"
    app.machine.phase = Phase.LOCKED

    GuardApp.on_gate_action(app, "cancel_quit")

    assert calls == ["lock"]
    assert app.gate_open is False and app.gate_window is None


def test_machine_config_keeps_live_budget_on_unrelated_settings(tmp_path):
    app = object.__new__(GuardApp)
    mc = GuardApp._machine_config_for(app, Config(interval_min=30), 3600.0,
                                      preserve_budget=True)
    mc2 = GuardApp._machine_config_for(app, Config(interval_min=45), 3600.0,
                                       preserve_budget=False)
    assert mc.interval_sec == pytest.approx(3600.0)
    assert mc2.interval_sec == pytest.approx(45 * 60.0)


def test_pick_cancel_keeps_minimized_and_throttles(tmp_path, no_windows):
    app = _app(tmp_path)
    app._prev_foreground = 555
    app.machine.phase = Phase.AWAIT_PICK

    app._on_pick_done({"result": "cancel", "reason": "esc"})

    assert app.machine.phase == Phase.AWAIT_PICK     # 没选时长：不放行
    assert no_windows["restore"] == []
    assert app._suppression_active() is True
    assert app._pick_next_at > time.monotonic()
    assert any(e.get("type") == "pick_cancel" for e in _events(tmp_path))

