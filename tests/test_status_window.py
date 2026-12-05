"""常驻状态窗：文案（观看期倒计时 / 非观看期显示状态）与开关持久化。"""
from __future__ import annotations

from types import SimpleNamespace

from guard.app import GuardApp
from guard.config import Config, load_config
from guard.machine import GuardMachine, MachineConfig, Phase
from guard.status_view import avail_text, status_text
from guard.ui.status_window import HOT_SIZE, REFRESH_MS, covers_monitor, in_hot_corner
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
    m = _machine(phase=Phase.COUNTING, session_watched=65.0, watched=60.0)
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
    absent = _machine(phase=Phase.ABSENT, watched=600.0)
    absent.watch_log = [(0.0, 600.0)]
    absent._now = 600.0
    assert avail_text(absent) == "可观看：回到浏览器还能看 20:00"
    assert avail_text(_machine(phase=Phase.INTERRUPT)).startswith("可观看：现在就可以")
    assert avail_text(_machine(phase=Phase.IDLE)).startswith("可观看：现在就可以")
    counting = _machine(phase=Phase.COUNTING)
    assert avail_text(counting, paused=True) == "可观看：恢复后还能看 30:00"


def test_absent_pause_keeps_remaining_visible():
    """后台/最小化暂停时也要能看到“本轮已看 / 还能看”，不能只剩一句状态。"""
    m = _machine(phase=Phase.ABSENT, session_watched=600.0, watched=600.0)
    m.watch_log = [(0.0, 600.0)]
    m._now = 600.0
    big, detail = status_text(m)
    assert big == "暂停计时"
    assert "本轮已看 10:00" in detail and "还能看 20:00" in detail


def test_paused_shows_remaining_budget():
    m = _machine(phase=Phase.COUNTING, session_watched=600.0, watched=600.0)
    m.watch_log = [(0.0, 600.0)]
    m._now = 600.0
    big, detail = status_text(m, paused=True)
    assert big == "已暂停"
    assert "还能看 20:00" in detail
    assert "还能看 20:00" in avail_text(m, paused=True)


def test_refresh_interval_is_subsecond():
    """状态窗刷新必须比 1 秒更密，倒计时才不会肉眼可见地卡住。"""
    assert REFRESH_MS <= 250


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
    assert HOT_SIZE == 10                                   # 需求：只有 10×10
    assert in_hot_corner(1919, 1079, rect) is True         # 正右下角
    assert in_hot_corner(1920 - HOT_SIZE, 1080 - HOT_SIZE, rect) is True   # 热区左上角（边界上）
    assert in_hot_corner(1920 - HOT_SIZE - 1, 1080 - HOT_SIZE - 1, rect) is False
    assert in_hot_corner(1900, 1000, rect) is False        # 旧 48 热区里的点不再触发
    assert in_hot_corner(1919, 500, rect) is False         # 只在右边、不在下面
    assert in_hot_corner(1000, 1079, rect) is False        # 只在下边、不在右边
    assert in_hot_corner(1000, 500, rect) is False


def test_fullscreen_detection_covers_monitor_only():
    """前台窗口铺满整屏（F11/无边框全屏/最大化）时才临时置顶。"""
    mon = [0, 0, 1920, 1080]
    assert covers_monitor((0, 0, 1920, 1080), mon) is True        # F11 全屏
    assert covers_monitor((-8, -8, 1928, 1088), mon) is True      # 最大化（含不可见边框）
    assert covers_monitor((0, 0, 1920, 1040), mon) is False       # 只铺到工作区
    assert covers_monitor((60, 60, 780, 460), mon) is False       # 普通窗口
    assert covers_monitor(None, mon) is False


def test_disarm_persists_feature_off(tmp_path):
    app = _app(tmp_path)
    app.cfg.status_window = True
    app.status_window_armed = True
    app.disarm_status_window()
    assert app.status_window_armed is False
    assert load_config(app.store.config_path).status_window is False
