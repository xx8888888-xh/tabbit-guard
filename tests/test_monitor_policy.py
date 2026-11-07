"""多屏策略：假布局解析、按屏取矩形、避免跨屏重叠。"""
from __future__ import annotations

from guard import winutil
from guard.config import Config

LAYOUT = ('[{"rect":[0,0,1920,1080],"dpi":96,"primary":true},'
          '{"rect":[1920,0,4480,1440],"dpi":144}]')


def test_simulated_layout_and_bounds(monkeypatch):
    monkeypatch.setenv("TABBIT_GUARD_MONITORS", LAYOUT)
    mons = winutil.monitors()
    assert [m["rect"] for m in mons] == [[0, 0, 1920, 1080], [1920, 0, 4480, 1440]]
    assert mons[0]["primary"] is True and mons[0]["dpi"] == 96
    assert mons[1]["primary"] is False and mons[1]["scale"] == 1.5
    assert winutil.virtual_screen() == (0, 0, 4480, 1440)
    assert winutil.primary_work_area() == (0, 0, 1920, 1080)
    assert winutil.overlay_bounds("primary") == (0, 0, 1920, 1080)
    assert winutil.overlay_bounds("all") == (0, 0, 4480, 1440)


def test_active_monitor_follows_point(monkeypatch):
    monkeypatch.setenv("TABBIT_GUARD_MONITORS", LAYOUT)
    monkeypatch.setenv("TABBIT_GUARD_ACTIVE_POINT", "2500,300")
    assert winutil.overlay_bounds("active") == (1920, 0, 2560, 1440)
    monkeypatch.setenv("TABBIT_GUARD_ACTIVE_POINT", "500,500")
    assert winutil.overlay_bounds("active") == (0, 0, 1920, 1080)


def test_overlay_bounds_never_straddle(monkeypatch):
    monkeypatch.setenv("TABBIT_GUARD_MONITORS", LAYOUT)
    for pref in ("primary", "all", "active"):
        x, y, w, h = winutil.overlay_bounds(pref)
        assert x == 0 or x == 1920
        assert w in (1920, 2560, 4480)
        assert (x, w) in ((0, 1920), (1920, 2560), (0, 4480))


def test_broken_layout_env_is_ignored(monkeypatch):
    monkeypatch.setenv("TABBIT_GUARD_MONITORS", "not-json")
    assert winutil.simulated_monitors() is None
    assert winutil.monitors()  # 回落到真实枚举，至少一块屏


def test_config_normalizes_monitor_choice():
    assert Config(overlay_monitor="active").normalized().overlay_monitor == "active"
    assert Config(overlay_monitor="primary").normalized().overlay_monitor == "primary"
    assert Config(overlay_monitor="whatever").normalized().overlay_monitor == "all"
