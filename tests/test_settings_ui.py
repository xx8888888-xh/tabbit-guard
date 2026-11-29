"""设置界面相关的最小单测：快捷时长、托盘“设置”入口、保存后即时生效。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from guard.app import GuardApp
from guard.autostart import startup_command
from guard.config import Config, load_config, save_config
from guard.gate_ui import pick_presets
from guard.store import Store


def _app(tmp_path) -> GuardApp:
    cfg = Config()
    cfg = cfg.normalized()
    return GuardApp(SimpleNamespace(after=lambda _ms, _fn: None), cfg, Store(tmp_path),
                    presence_source=object(), test_mode=True)


def test_pick_presets_follows_single_view_duration():
    assert pick_presets(30) == (30, 60)
    assert pick_presets(45) == (45, 60)          # 设置里改成 45 分钟 → 第一项就是 45
    assert pick_presets(60) == (60, 30)          # 和 1 小时重复时补一个 30，仍有两项
    assert pick_presets(5) == (5, 60)
    assert pick_presets(720) == (720, 60)
    assert pick_presets("bad") == (30, 60)       # 坏值回落到默认
    assert pick_presets(9999) == (720, 60)       # 超范围收敛到 720


def test_tray_settings_command_opens_settings(tmp_path, monkeypatch):
    """托盘菜单只入队：主线程 poll_commands 看到 settings 就打开设置窗。"""
    app = _app(tmp_path)
    opened: list[int] = []
    monkeypatch.setattr(app, "open_settings", lambda: opened.append(1))

    app.commands.put({"cmd": "settings"})
    app.poll_commands()

    assert opened == [1]


def test_settings_saved_reloads_config_immediately(tmp_path, monkeypatch):
    """设置窗保存（写盘 + 回调）后，守门员立刻按新节奏计时。"""
    app = _app(tmp_path)
    path = app.store.config_path
    save_config(Config(), path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update({"interval_min": 45, "lock_min": 12, "mini_rest_sec": 40,
                 "background_image": "C:/tmp/bg.png"})
    path.write_text(json.dumps(data), encoding="utf-8")

    app._on_settings_closed(True)

    assert app.cfg.interval_min == 45.0
    assert app.cfg.lock_min == 12.0
    assert app.cfg.mini_rest_sec == 40.0
    assert app.machine.cfg.interval_sec == 45.0 * 60.0
    assert app.machine.cfg.lock_sec == 12.0 * 60.0
    assert app.machine.cfg.mini_lock_sec == 40.0
    assert app.cfg.background_image.endswith("bg.png")
    assert load_config(path).interval_min == 45.0
    assert app._settings_win is None


def test_settings_cancel_does_not_touch_config(tmp_path):
    app = _app(tmp_path)
    before = app.cfg.interval_min
    app._on_settings_closed(False)
    assert app.cfg.interval_min == before


def test_sound_enabled_roundtrip_and_legacy_default(tmp_path):
    path = tmp_path / "config.json"
    assert Config().sound_enabled is True                 # 老配置缺字段时默认开
    save_config(Config(sound_enabled=False), path)
    assert load_config(path).sound_enabled is False

    app = _app(tmp_path)
    app._beep("unit")                                    # test_mode：不响也不抛
    app.cfg.sound_enabled = False
    app._beep("unit")


def test_autostart_command_is_hidden_and_detached():
    cmd = startup_command()
    assert "--hidden" in cmd and "--auto" in cmd
    assert cmd.startswith('"')                           # 路径带空格也能正确解析
    if getattr(__import__("sys"), "frozen", False):
        assert "run.py" not in cmd
    else:
        assert "run.py" in cmd
