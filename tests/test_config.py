"""配置读写与校验。"""
from __future__ import annotations

import json

from guard.config import Config, load_config, save_config, update_config


def test_update_config_merges_and_normalizes(tmp_path):
    """设置窗保存：只改指定字段，其余保持；未知字段忽略；normalized 后写回。"""
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"interval_min": 20, "lock_min": 5, "theme": "cream",
                             "process_names": ["chrome"]}), encoding="utf-8")
    cfg = update_config(p, interval_min=60, mini_rest_sec=45, theme="night", nope=1)
    assert cfg.interval_min == 60.0 and cfg.mini_rest_sec == 45.0 and cfg.theme == "night"
    assert cfg.lock_min == 5.0 and cfg.process_names == ["chrome"]
    again = load_config(p)
    assert again.interval_min == 60.0 and again.theme == "night" and again.mini_rest_sec == 45.0


def test_defaults():
    c = Config()
    assert c.interval_min == 30 and c.grace_min == 5
    assert c.extend_options == [1, 2, 3, 4, 5]
    assert c.count_when_minimized is False


def test_production_defaults_are_30_and_10():
    """守门：生产默认必须是 30 分钟打断 / 10 分钟禁看 / 30 秒强制休息，time_scale=1.0（真实时间）。

    验收场景 L 只通过各实例自己的 config.json 注入 time_scale 压缩时间，
    这里断言“默认值没被顺手改小”，也别把 30/10 换成更短的时长。
    """
    c = Config()
    assert c.interval_min == 30.0
    assert c.lock_min == 10.0
    assert c.mini_rest_sec == 30.0
    assert c.grace_min == 5.0
    assert c.time_scale == 1.0
    assert c.interval_sec == 1800.0
    assert c.grace_sec == 300.0
    n = Config().normalized()
    assert n.interval_min == 30.0 and n.grace_min == 5.0
    assert n.interval_sec == 1800.0
    assert n.extension_sec(1) == 60.0 and n.extension_sec(5) == 300.0


def test_normalize_process_names():
    c = Config(process_names=["Tabbit Browser.exe", "  ", "TABBIT"]).normalized()
    assert c.process_names == ["tabbit browser", "tabbit"]


def test_clamp_values():
    c = Config(interval_min=-5, grace_min=999, extend_options=[0, 9, 99]).normalized()
    assert c.interval_min >= 0.05
    assert c.grace_min <= 120
    assert c.extend_options == [9]


def test_background_blur_in_range():
    assert Config(background_blur=6).normalized().background_blur == 6
    assert Config(background_blur=-3).normalized().background_blur == 0
    assert Config(background_blur=99).normalized().background_blur == 12


def test_roundtrip(tmp_path):
    p = tmp_path / "config.json"
    c = Config(interval_min=25, background_image="C:/x.png")
    save_config(c, p)
    loaded = load_config(p)
    assert loaded.interval_min == 25
    assert loaded.background_image == "C:/x.png"


def test_missing_or_broken_file(tmp_path):
    assert load_config(tmp_path / "nope.json").interval_min == 30
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    problems: list[str] = []
    assert load_config(bad, problems).interval_min == 30
    assert problems and problems[0].startswith("config_invalid")


def test_non_object_root(tmp_path):
    p = tmp_path / "arr.json"
    p.write_text('[1, 2, 3]', encoding="utf-8")
    problems: list[str] = []
    assert load_config(p, problems).interval_min == 30
    assert problems and "不是对象" in problems[0]


def test_watcher_ignores_broken_config(tmp_path):
    from guard.config import ConfigWatcher

    p = tmp_path / "c.json"
    save_config(Config(interval_min=25), p)
    errors: list[str] = []
    w = ConfigWatcher(p, poll_sec=0, on_error=errors.append)
    w.baseline()
    p.write_text('{"interval_min": 30,', encoding="utf-8")
    assert w.poll(now=w._last + 10) is None  # 非法 JSON 不热更新
    assert errors and errors[0].startswith("config_invalid")


def test_unknown_keys_ignored(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"interval_min": 10, "unknown": 1}', encoding="utf-8")
    assert load_config(p).interval_min == 10


def test_nan_and_infinity_fall_back_to_defaults():
    """JSON 里的 NaN/Infinity 会让 min/max 失效（interval_sec=nan → 永不打断）。"""
    c = Config(interval_min=float("nan"), lock_min=float("inf"), grace_min=float("-inf"),
               mini_rest_sec=float("nan"), extend_options=["x", 3, None]).normalized()
    assert c.interval_min == 30.0
    assert c.lock_min == 10.0
    assert c.grace_min == 5.0
    assert c.mini_rest_sec == 30.0
    assert c.extend_options == [3]
    assert c.interval_sec == 1800.0


def test_save_config_is_atomic_and_reloadable(tmp_path):
    p = tmp_path / "c.json"
    save_config(Config(interval_min=20), p)
    assert load_config(p).interval_min == 20
    assert not list(tmp_path.glob("*.tmp"))
