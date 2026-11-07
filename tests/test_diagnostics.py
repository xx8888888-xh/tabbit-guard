"""导出诊断包：zip 能打开、必需项齐全、脱敏字段确实剔除、缺项不整体失败。"""
from __future__ import annotations

import json
import queue
import time
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace

from guard.app import GuardApp
from guard.config import Config
from guard.diagnostics import REQUIRED_ITEMS, build_diagnostic_zip, sanitize_config
from guard.store import Store

FAKE_TOKEN = "sk-FAKE-1234567890abcdef"


def _seed(store: Store, *, old_event_days: int | None = None,
          screenshot: bool = True, token: bool = True) -> None:
    store.dir.mkdir(parents=True, exist_ok=True)
    logs = store.dir / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "guard.log").write_text("2026-11-07 INFO startup\n", encoding="utf-8")

    store.log("watch", seconds=12.0)  # 今天
    if old_event_days is not None:
        store.log("interrupt", ts=time.time() - timedelta(days=old_event_days).total_seconds())

    payload = Config().to_dict()
    if token:
        payload["api_token"] = FAKE_TOKEN
        payload["nested"] = {"password": "hunter2", "cookie": "sid=abc", "keep": 1}
        payload["background_image"] = r"C:\Users\xx\Pictures\bg.png"
    store.config_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    if screenshot:
        # 抓图是边算边写盘的；诊断包只认 >=1000 字节的成品，避免收到半截文件
        (store.dir / "last-interrupt.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"shot" * 600)


def _build(store: Store, out, **kw) -> dict:
    return build_diagnostic_zip(
        store=store, cfg=Config(), out_dir=out, days=kw.pop("days", 7),
        selfcheck={"ok": True, "summary": "4/4 全部通过", "items": []}, **kw)


def _read_all(zip_path) -> dict[str, str]:
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.testzip() is None
        return {n: zf.read(n).decode("utf-8", errors="replace")
                for n in zf.namelist() if n.endswith((".txt", ".json", ".jsonl", ".log"))}


def test_zip_opens_with_required_items(tmp_path):
    store = Store(tmp_path / "data")
    _seed(store)
    res = _build(store, tmp_path / "out")
    path = res["path"]

    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
    for name in REQUIRED_ITEMS:
        assert name in names, name
    assert "logs/guard.log" in names
    assert "events.jsonl" in names
    assert "screenshot-last-interrupt.png" in names

    files = _read_all(path)
    readme = files["README.txt"]
    assert "这是 Tabbit Guard 在本机自动生成的排障资料包" in readme
    assert "给维护者看" in readme
    assert "包内包含" in readme
    assert "不联网" in readme

    system = json.loads(files["system.json"])
    assert system["displays"]["count"] >= 1
    assert isinstance(system["displays"]["monitors"], list)
    assert "webview2" in system and "windows" in system

    ui = json.loads(files["ui-version.json"])
    assert ui["sha256"] and ui["bytes"] > 0
    assert ui["manifest_matches"] is True


def test_fake_token_is_stripped_and_paths_kept(tmp_path):
    store = Store(tmp_path / "data")
    _seed(store, token=True)
    res = _build(store, tmp_path / "out")

    removed = res["sanitized_removed"]
    assert "api_token" in removed
    assert "nested.password" in removed
    assert "nested.cookie" in removed

    files = _read_all(res["path"])
    sanitized = files["config.sanitized.json"]
    assert FAKE_TOKEN not in sanitized
    assert "hunter2" not in sanitized
    assert "sid=abc" not in sanitized
    # 路径类字段保留（复现需要知道背景图在哪），但值里不能有凭据
    parsed = json.loads(sanitized)
    assert parsed["background_image"] == r"C:\Users\xx\Pictures\bg.png"
    assert parsed["nested"] == {"keep": 1}
    assert "已剔除" in files["README.txt"]


def test_sanitize_config_handles_nested_lists():
    data = {"ok": 1, "auth": {"bearer": "x"}, "items": [{"api-key": "y", "name": "keep"}]}
    clean, removed = sanitize_config(data)
    assert clean == {"ok": 1, "auth": {}, "items": [{"name": "keep"}]}
    assert sorted(removed) == ["auth.bearer", "items[0].api-key"]


def test_missing_items_do_not_fail_export(tmp_path):
    store = Store(tmp_path / "data")  # 全新目录：无日志、无事件、无配置、无截图
    res = _build(store, tmp_path / "out")
    assert res["ok"] is True
    assert "logs/guard.log（程序还没写过日志）" in res["missing"]
    assert any("events.jsonl" in m for m in res["missing"])
    assert any("截图" in m for m in res["missing"])

    files = _read_all(res["path"])
    for name in REQUIRED_ITEMS:
        assert name in files
    readme = files["README.txt"]
    assert "缺失的项" in readme
    assert "logs/guard.log" in readme
    assert "最近一次打断画面" in readme or "截图" in readme


def test_events_limited_to_recent_days(tmp_path):
    store = Store(tmp_path / "data")
    _seed(store, old_event_days=30)
    res = _build(store, tmp_path / "out", days=3)
    files = _read_all(res["path"])
    events = [json.loads(line) for line in files["events.jsonl"].splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["type"] == "watch"
    assert f"最近 3 天，1 条" in files["README.txt"]
    assert res["days"] == 3


def test_screenshot_missing_is_only_a_note(tmp_path):
    store = Store(tmp_path / "data")
    _seed(store, screenshot=False)
    res = _build(store, tmp_path / "out")
    assert res["ok"] is True
    assert any("截图" in m for m in res["missing"])
    with zipfile.ZipFile(res["path"]) as zf:
        assert "screenshot-last-interrupt.png" not in zf.namelist()


def test_same_second_does_not_overwrite(tmp_path):
    store = Store(tmp_path / "data")
    _seed(store)
    now = datetime(2026, 11, 7, 12, 0, 0).timestamp()
    first = _build(store, tmp_path / "out", now=now)["path"]
    second = _build(store, tmp_path / "out", now=now)["path"]
    assert first != second
    assert first.endswith("120000.zip")
    assert second.endswith("120000-1.zip")


def test_app_command_exports_and_reports_path(tmp_path):
    """托盘命令 → poll_commands → 同一套打包逻辑，并把路径写进状态/事件。"""
    app = object.__new__(GuardApp)
    app.cfg = Config()
    app.store = Store(tmp_path / "data")
    app.tray = SimpleNamespace(notify=lambda *a, **k: None)
    app.last_export = None
    app.diagnostics_note = ""
    app.on_state_change = None
    app.root = None
    app.selfcheck = {}
    app.commands = queue.Queue()
    app.commands.put({"cmd": "export_diagnostics", "dir": str(tmp_path / "out")})

    GuardApp.poll_commands(app)

    assert app.last_export is not None
    assert app.last_export["path"].endswith(".zip")
    assert "诊断包已保存" in app.diagnostics_note
    evt = [e for e in app.store.read_events() if e.get("type") == "diagnostics_export"]
    assert evt and evt[-1]["ok"] is True
    assert evt[-1]["path"] == app.last_export["path"]


def test_cli_export(tmp_path, monkeypatch):
    import run

    monkeypatch.setenv("TABBIT_GUARD_DATA", str(tmp_path / "data"))
    out = tmp_path / "out"
    assert run.main(["--export-diagnostics", str(out), "--diagnostics-days", "2"]) == 0
    zips = sorted(out.glob("TabbitGuard-diagnostics-*.zip"))
    assert zips and zips[-1].stat().st_size > 0
    events = Store(tmp_path / "data").read_events()
    rec = [e for e in events if e.get("type") == "diagnostics_export"]
    assert rec and rec[-1]["source"] == "cli" and rec[-1]["days"] == 2
