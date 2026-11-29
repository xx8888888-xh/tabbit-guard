"""常驻状态窗：文案（观看期倒计时 / 非观看期显示状态）与开关持久化。"""
from __future__ import annotations

from types import SimpleNamespace

from guard.app import GuardApp
from guard.config import Config, load_config
from guard.machine import GuardMachine, MachineConfig, Phase
from guard.status_view import avail_text, status_text
from guard.ui.status_window import in_hot_corner
from guard.store import Store


def _app(tmp_path) -> GuardApp:
    return GuardApp(SimpleNamespace(after=lambda _ms, _fn: None), Config().normalized(),
                    Store(tmp_path), presence_source=object(), test_mode=True)


def _machine(**kw) -> GuardMachine:
    m = GuardMachine(MachineConfig(interval_sec=1800, window_sec=3600, absent_end_sec=90,
                                   lock_sec=600, mini_lock_sec=30, cycle_cap_sec=300))
    for key, value in kw.items():
        setattr(m, key, value)
    return m


def test_counting_shows_time_until_forced_rest():
    m = _machine(phase=Phase.COUNTING, session_watched=65.0)
    m.watch_log = [(0.0, 60.0)]
    m._now = 60.0
    big, detail = status_text(m)
    assert big == "距离强制休息 29:00"
    assert detail == "本轮已看 01:05"
    assert avail_text(m) == "可观看：还能看 29:00"


def test_extend_shows_extra_left_then_rest():
    m = _machine(phase=Phase.EXTEND, extra_left=125.0)
    big, detail = status_text(m)
    assert big == "继续看剩余 02:05"
    assert "连续强制休息 10 分钟" in detail or "强制休息 10 分钟" in detail


def test_locked_states_show_countdown():
    mini = _machine(phase=Phase.LOCKED, lock_kind="mini", lock_left=18.0)
    assert status_text(mini)[0] == "冷静休息 00:18"
    assert avail_text(mini) == "可观看：还需等待 00:18"
    full = _machine(phase=Phase.LOCKED, lock_kind="full", lock_left=540.0)
    assert status_text(full)[0] == "强制休息 09:00"
    assert "最小化" in status_text(full)[1]
    assert avail_text(full) == "可观看：还需等待 09:00"


def test_non_watching_states_say_you_can_watch_now():
    await_pick = _machine(phase=Phase.AWAIT_PICK)
    assert avail_text(await_pick) == "可观看：现在就可以（点开浏览器确认时长）"
    assert avail_text(_machine(phase=Phase.ABSENT)).startswith("可观看：现在就可以")
    assert avail_text(_machine(phase=Phase.INTERRUPT)).startswith("可观看：现在就可以")
    assert avail_text(_machine(phase=Phase.IDLE)).startswith("可观看：现在就可以")
    assert avail_text(_machine(phase=Phase.COUNTING), paused=True) == "可观看：恢复计时后即可继续"


def test_non_watching_states_show_state():
    assert status_text(_machine(phase=Phase.AWAIT_PICK))[0] == "休息已结束"
    assert status_text(_machine(phase=Phase.ABSENT))[0] == "暂停计时"
    assert status_text(_machine(phase=Phase.INTERRUPT))[0] == "该停一下了"
    assert status_text(_machine(phase=Phase.IDLE))[0] == "未开始"
    assert status_text(_machine(phase=Phase.COUNTING), paused=True)[0] == "已暂停"


def test_status_window_ipc_and_toggle_commands(tmp_path, monkeypatch):
    app = _app(tmp_path)
    shown: list[int] = []
    hidden: list[int] = []
    monkeypatch.setattr(app, "show_status_window", lambda: shown.append(1))
    monkeypatch.setattr(app, "hide_status_window", lambda: hidden.append(1))

    for name, bucket in (("status_window_show", shown), ("status_window_hide", hidden)):
        app.commands.put({"cmd": name})
    app.poll_commands()
    assert shown == [1] and hidden == [1]


def test_status_window_visibility_is_persisted(tmp_path):
    app = _app(tmp_path)
    app.cfg.status_window = True
    app._persist_status_window(False)
    assert load_config(app.store.config_path).status_window is False
    assert app.cfg.status_window is False

    app._persist_status_window(True)
    assert load_config(app.store.config_path).status_window is True


def test_auto_hide_does_not_disable_edge_trigger(tmp_path):
    """鼠标移开自动收起只是 visible=False，不能把“碰边弹出”功能关掉。"""
    app = _app(tmp_path)
    app._on_status_visibility(True)
    assert app.status_window_visible is True
    app._on_status_visibility(False)
    assert app.status_window_visible is False
    assert app.status_window_armed is True
    assert load_config(app.store.config_path).status_window is True


def test_hot_zone_is_only_bottom_right_corner():
    rect = [0, 0, 1920, 1080]
    assert in_hot_corner(1919, 1079, rect) is True      # 正右下角
    assert in_hot_corner(1830, 990, rect) is True       # 右下角 90px 范围
    assert in_hot_corner(1919, 500, rect) is False      # 只在右边、不在下面
    assert in_hot_corner(1000, 1079, rect) is False     # 只在下边、不在右边
    assert in_hot_corner(1000, 500, rect) is False


def test_disarm_persists_feature_off(tmp_path):
    app = _app(tmp_path)
    app.cfg.status_window = True
    app.status_window_armed = True
    app.disarm_status_window()
    assert app.status_window_armed is False
    assert load_config(app.store.config_path).status_window is False
