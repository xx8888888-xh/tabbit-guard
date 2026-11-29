"""提醒期间“按住浏览器”：还原就被压回，反复还原反复压，确认可看/解锁后立即停手。

覆盖：全屏/普通提醒期压制、锁定禁看期继续压制、确认（再给 5 分钟）后不再压、
解锁后不再压、同一窗口不刷事件、非提醒时段绝不碰用户浏览器、新开的窗口也会被压回、
非白名单类名/pid 不在检测名单里的浏览器窗口按进程名照样被压回、无关程序不误伤。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import guard.detect as detect
from guard import winutil
from guard.app import GuardApp
from guard.config import Config
from guard.detect import Presence
from guard.machine import GuardMachine, MachineConfig, Phase
from guard.store import Store

BROWSER = 7002
NEW_WINDOW = 7003
TABBIT_EXE = r"D:\software\Tabbit Browser\Application\Tabbit Browser.exe"


class _Overlay:
    """只提供压制逻辑需要的字段，不启动真实窗口。"""

    host_pid = 9001
    hwnd = 7999

    def close(self) -> None:
        pass

    def drain_events(self) -> list[dict]:
        return []

    def update_spec(self, spec: dict) -> None:
        pass


class _Windows:
    """假窗口表（hwnd -> 是否最小化 + 类名/进程），记录每次最小化调用，便于断言幂等。"""

    def __init__(self, hwnds: list[int]) -> None:
        self.state = {h: False for h in hwnds}
        self.meta = {h: {"class": "Chrome_WidgetWin_1", "pid": 4242} for h in hwnds}
        self.calls: list[int] = []

    def add(self, hwnd: int, cls: str = "Chrome_WidgetWin_1", pid: int = 4242) -> None:
        self.state[int(hwnd)] = False
        self.meta[int(hwnd)] = {"class": cls, "pid": int(pid)}

    # --- winutil 替身 ---
    def is_minimized(self, hwnd: int) -> bool:
        return bool(self.state.get(int(hwnd), True))

    def minimize_window(self, hwnd: int) -> bool:
        hwnd = int(hwnd)
        self.calls.append(hwnd)
        if hwnd not in self.state:
            return False
        self.state[hwnd] = True
        return True

    def window_alive(self, hwnd: int) -> bool:
        return int(hwnd) in self.state

    def top_level_windows(self, window_classes=None) -> list[dict]:
        out: list[dict] = []
        for h, minimized in self.state.items():
            cls = str(self.meta[h]["class"])
            if window_classes and cls not in window_classes:
                continue
            out.append({"hwnd": h, "class": cls, "pid": int(self.meta[h]["pid"]),
                        "minimized": minimized})
        return out

    def foreground_hwnd(self) -> int:
        return 0

    # --- 模拟用户动作 ---
    def restore(self, hwnd: int = BROWSER) -> None:
        self.state[int(hwnd)] = False


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _of(tmp_path: Path, kind: str) -> list[dict]:
    return [e for e in _events(tmp_path) if e.get("type") == kind]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    wins = _Windows([BROWSER])
    for name in ("is_minimized", "minimize_window", "window_alive",
                 "top_level_windows", "foreground_hwnd"):
        monkeypatch.setattr(winutil, name, getattr(wins, name))
    # pid → exe：5555 是 Tabbit（但检测名单里没有），6006 是无关程序
    exes = {4242: TABBIT_EXE, 5555: TABBIT_EXE, 6006: r"C:\Windows\explorer.exe"}
    monkeypatch.setattr(detect, "exe_path", lambda pid: exes.get(int(pid), ""))

    cfg = Config()
    cfg = cfg.normalized()
    app = GuardApp(SimpleNamespace(after=lambda _ms, _fn: None,
                                   after_cancel=lambda _job: None),
                   cfg, Store(tmp_path), presence_source=object(), test_mode=True)
    app.machine = GuardMachine(MachineConfig(interval_sec=1200.0, window_sec=3600.0,
                                             absent_end_sec=90.0, lock_sec=300.0,
                                             cycle_cap_sec=300.0), now=0.0)
    app.machine.session_active = True
    app.overlay = _Overlay()
    app._overlay_kind = "interrupt"
    app._last_status = Presence(detected=True, has_window=True, counts=True, running=True,
                               window_count=1, pids=(4242,), foreground=True,
                               window_hwnd=BROWSER)
    app._prev_foreground = BROWSER
    return app, wins, tmp_path


def _scan(app: GuardApp) -> None:
    """绕过 0.2s 扫描节流与 0.4s 重试节流，模拟“用户隔了一会儿又点回来”。"""
    app._suppress_at = 0.0
    app._suppress_try_at.clear()
    app._suppress_tick()


def test_restore_is_pushed_back_repeatedly(env):
    app, wins, tmp = env
    app.machine.fire_interrupt(1.0)
    app._start_suppression()
    assert app._suppress_on is True

    # 第一次：浏览器仍开着 → 压回任务栏
    _scan(app)
    assert wins.state[BROWSER] is True
    assert wins.calls == [BROWSER]

    # 已经最小化：再扫两次也不应重复动手（幂等）
    _scan(app)
    _scan(app)
    assert wins.calls == [BROWSER]

    # 用户点回来 → 再次被压回
    wins.restore()
    _scan(app)
    assert wins.state[BROWSER] is True
    assert wins.calls == [BROWSER, BROWSER]

    # 再点回来 → 再压回
    wins.restore()
    _scan(app)
    assert wins.state[BROWSER] is True
    assert wins.calls == [BROWSER, BROWSER, BROWSER]

    # 事件不刷屏：2 秒节流内同一窗口只留一条
    assert len(_of(tmp, "browser_suppress")) <= 1
    assert _of(tmp, "browser_suppress_start")


def test_new_browser_window_is_also_suppressed(env):
    app, wins, _tmp = env
    app.machine.fire_interrupt(1.0)
    app._start_suppression()
    wins.add(NEW_WINDOW)                  # 用户新开了一个浏览器顶层窗口
    _scan(app)
    assert wins.state[BROWSER] is True
    assert wins.state[NEW_WINDOW] is True


def test_confirm_to_view_stops_suppression(env):
    app, wins, tmp = env
    app.machine.fire_interrupt(1.0)
    app._start_suppression()
    _scan(app)
    assert wins.state[BROWSER] is True

    # “再给我 5 分钟”：确认可以看了 → 压制立即失效
    assert app.machine.resolve_extend(5.0) > 0
    assert app.machine.phase is Phase.EXTEND
    app._sync_suppression()
    assert app._suppress_on is False

    wins.restore()
    _scan(app)
    assert wins.state[BROWSER] is False   # 确认后不再压
    assert wins.calls == [BROWSER]
    end = _of(tmp, "browser_suppress_end")
    assert end and end[-1].get("phase") == Phase.EXTEND.value


def test_study_keeps_suppressing_until_user_confirms_next_round(env):
    app, wins, tmp = env
    app.machine.fire_interrupt(1.0)
    app._start_suppression()
    _scan(app)
    assert wins.state[BROWSER] is True

    # “我去学习”：进入 10 分钟禁看，锁定期间仍按住浏览器
    app.machine.resolve_study()
    assert app.machine.phase is Phase.LOCKED
    app._sync_suppression()
    assert app._suppress_on is True
    wins.restore()
    _scan(app)
    assert wins.state[BROWSER] is True
    assert wins.calls == [BROWSER, BROWSER]

    # 10 分钟休息结束 → 浏览器继续保持最小化，压制也不解除
    app.machine.lock_left = 0.05
    app.machine.tick(0.2, present=True)
    assert app.machine.phase is Phase.AWAIT_PICK
    app._sync_suppression()
    assert app._suppress_on is True
    wins.restore()
    _scan(app)
    assert wins.state[BROWSER] is True           # 又点开 → 又压回去
    assert not _of(tmp, "browser_suppress_end")

    # 用户点开后被问“这次看多久”，确认 30 分钟 → 才真正放行
    app.machine.set_watch_limit(1800)
    app._sync_suppression()
    assert app._suppress_on is False
    wins.restore()
    _scan(app)
    assert wins.state[BROWSER] is False
    assert _of(tmp, "browser_suppress_end")


def test_no_suppression_outside_reminder(env):
    app, wins, tmp = env
    app.machine.tick(0.5, present=True)   # COUNTING：正常浏览时段
    assert app.machine.phase is Phase.COUNTING
    app._sync_suppression()
    assert app._suppress_on is False
    _scan(app)
    assert wins.calls == []
    assert not _of(tmp, "browser_suppress")
    assert not _of(tmp, "browser_suppress_start")


def test_suppress_by_process_name_not_window_class(env):
    """实测 Tabbit 还有 Chrome_WidgetWin_0 类名；pid 不在检测名单时按 exe 名照样压回。"""
    app, wins, _tmp = env
    odd_class = 7010
    wins.add(odd_class, cls="Chrome_WidgetWin_0", pid=5555)   # 浏览器，但类名/pid 都不在预期里
    other_app = 7011
    wins.add(other_app, cls="Notepad", pid=6006)              # 无关程序：绝不能被最小化

    app.machine.fire_interrupt(1.0)
    app._start_suppression()
    _scan(app)

    assert wins.state[BROWSER] is True
    assert wins.state[odd_class] is True
    assert wins.state[other_app] is False
    assert other_app not in wins.calls

    # 用户点回来 → 两个浏览器窗口都被压回
    wins.restore(BROWSER)
    wins.restore(odd_class)
    wins.state[other_app] = False
    _scan(app)
    assert wins.state[BROWSER] is True
    assert wins.state[odd_class] is True
    assert wins.state[other_app] is False
