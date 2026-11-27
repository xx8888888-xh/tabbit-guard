"""入口强制层：密码不可绕过 + 心跳判活 + 并发锁 + 退出冷却。"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

from guard import gate_flow, launcher
from guard.store import Store


@pytest.fixture
def guard_env(tmp_path, monkeypatch):
    """把 gate.dat / 数据目录都指到临时目录，绝不碰真实密码与日志。"""
    monkeypatch.setenv("TABBIT_GUARD_GATE", str(tmp_path / "gate.dat"))
    monkeypatch.setattr(launcher, "find_browser_exe", lambda cfg: "C:/fake/Tabbit Browser.exe")
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (True, "tick_age_ms=200"))
    calls = {"auth": 0, "launch": 0, "minimize": 0, "foreground": 0, "ensure": 0,
             "dialog": 0, "info": 0, "ensure_keep": None, "cmds": []}

    def fake_pick(**kwargs):
        calls["auth"] += 1
        return {"result": "ok", "minutes": 30}

    monkeypatch.setattr("guard.gate_ui.run_pick_minutes", fake_pick)
    monkeypatch.setattr(launcher, "launch", lambda exe: calls.__setitem__("launch", calls["launch"] + 1))
    monkeypatch.setattr(launcher, "minimize", lambda cfg: (calls.__setitem__("minimize", calls["minimize"] + 1) or 1))
    monkeypatch.setattr(launcher, "foreground", lambda cfg: (calls.__setitem__("foreground", calls["foreground"] + 1) or True))
    monkeypatch.setattr(gate_flow, "_error_dialog", lambda *a, **k: calls.__setitem__("dialog", calls["dialog"] + 1))
    monkeypatch.setattr(gate_flow, "_info_dialog", lambda *a, **k: calls.__setitem__("info", calls["info"] + 1))

    def fake_ensure(data_dir, timeout=gate_flow.GUARD_START_TIMEOUT, progress=None,
                    *, keep_cooldown=False):
        calls["ensure"] += 1
        calls["ensure_keep"] = keep_cooldown
        return True, "already_running"

    monkeypatch.setattr(gate_flow, "ensure_guard", fake_ensure)
    monkeypatch.setattr(gate_flow, "send_command",
                        lambda _d, cmd, **k: (calls["cmds"].append(cmd) or {"ok": True}))
    return calls


def write_state(tmp_path, **fields):
    Store(tmp_path).save_state({"saved_epoch": time.time(), "machine": {}, **fields})


def events(tmp_path) -> list[dict]:
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------- 心跳判活
def test_guard_health_uses_fresh_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "send_command",
                        lambda *a, **k: {"app": {"running": True, "tick_age_ms": 400}})
    ok, detail = gate_flow.guard_health(tmp_path)
    assert ok is True and "tick_age_ms=400" in detail


def test_guard_health_rejects_stale_heartbeat(tmp_path, monkeypatch):
    """进程应答了、但主线程 9 秒没 tick：按不活处理（不是“进程在就算活”）。"""
    monkeypatch.setattr(gate_flow, "send_command",
                        lambda *a, **k: {"app": {"running": True, "tick_age_ms": 9000}})
    ok, detail = gate_flow.guard_health(tmp_path)
    assert ok is False and "stale_heartbeat" in detail


def test_guard_health_no_response_is_dead(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "send_command", lambda *a, **k: None)
    ok, detail = gate_flow.guard_health(tmp_path)
    assert ok is False and detail == "no_response"


def test_guard_health_missing_tick_age_is_dead(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "send_command",
                        lambda *a, **k: {"app": {"running": True}})
    ok, detail = gate_flow.guard_health(tmp_path)
    assert ok is False and detail == "no_tick_age_ms"


# ---------------------------------------------------------------- 并发锁
def test_launch_lock_fresh_blocks_second_entry(tmp_path):
    assert gate_flow.acquire_launch_lock(tmp_path) is True
    assert gate_flow.acquire_launch_lock(tmp_path) is False
    gate_flow.release_launch_lock(tmp_path)
    assert gate_flow.acquire_launch_lock(tmp_path) is True
    gate_flow.release_launch_lock(tmp_path)


def test_launch_lock_expires_after_30s(tmp_path):
    assert gate_flow.acquire_launch_lock(tmp_path) is True
    path = tmp_path / gate_flow.LAUNCH_LOCK_NAME
    old = time.time() - gate_flow.LAUNCH_LOCK_TTL_SEC - 5
    os.utime(path, (old, old))
    assert gate_flow.acquire_launch_lock(tmp_path) is True, "30 秒过期的锁必须能被抢走"
    gate_flow.release_launch_lock(tmp_path)


def test_ensure_guard_reuses_healthy_instance(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "send_command",
                        lambda *a, **k: {"app": {"running": True, "tick_age_ms": 300}})
    spawned: list = []
    monkeypatch.setattr(gate_flow.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    ok, why = gate_flow.ensure_guard(tmp_path)
    assert ok is True and why == "already_running" and spawned == []


def test_ensure_guard_stale_instance_does_not_spawn_second_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "HEARTBEAT_GRACE_SEC", 0.0)
    monkeypatch.setattr(gate_flow, "send_command",
                        lambda *a, **k: {"app": {"running": True, "tick_age_ms": 12000}})
    spawned: list = []
    monkeypatch.setattr(gate_flow.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    ok, why = gate_flow.ensure_guard(tmp_path)
    assert ok is False and "心跳停摆" in why and spawned == []


def test_ensure_guard_spawns_and_waits_for_heartbeat(tmp_path, monkeypatch):
    """先无应答 → 拉起；拉起后必须等到心跳新鲜才算成功（不是等到端口打开）。"""
    spawned: list = []

    def fake_popen(*a, **k):
        spawned.append(a)
        return object()

    def fake_send(*a, **k):
        if not spawned:
            return None
        return {"app": {"running": True, "tick_age_ms": 120}}

    monkeypatch.setattr(gate_flow.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(gate_flow, "send_command", fake_send)
    progress: list[float] = []
    ok, why = gate_flow.ensure_guard(tmp_path, timeout=5.0, progress=progress.append)
    assert ok is True and why == "started"
    assert len(spawned) == 1
    assert not (tmp_path / gate_flow.LAUNCH_LOCK_NAME).exists(), "finally 必须删锁"


def test_ensure_guard_timeout_returns_with_reason(tmp_path, monkeypatch):
    """拉起失败时 0.3 秒就带着原因返回，进度回调用过，不会无限等待。"""
    monkeypatch.setattr(gate_flow.subprocess, "Popen", lambda *a, **k: object())
    monkeypatch.setattr(gate_flow, "send_command", lambda *a, **k: None)
    progress: list[float] = []
    ok, why = gate_flow.ensure_guard(tmp_path, timeout=0.3, progress=progress.append)
    assert ok is False and "没有心跳" in why
    assert progress and progress[0] >= 0
    assert not (tmp_path / gate_flow.LAUNCH_LOCK_NAME).exists()


def test_ensure_guard_two_entries_only_one_popen(tmp_path, monkeypatch):
    """两个入口同时启动：只能有一个 Popen，另一个只等心跳复用（不许出现孤儿）。"""
    spawned: list = []
    lock = threading.Lock()

    def fake_popen(*a, **k):
        with lock:
            spawned.append(a)
        time.sleep(0.15)      # 模拟启动耗时
        return object()

    def fake_send(*a, **k):
        with lock:
            fresh = bool(spawned)
        if not fresh:
            return None
        return {"app": {"running": True, "tick_age_ms": 80}}

    monkeypatch.setattr(gate_flow.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(gate_flow, "send_command", fake_send)
    results: list[tuple[bool, str]] = []
    barrier = threading.Barrier(2)

    def run():
        barrier.wait()
        results.append(gate_flow.ensure_guard(tmp_path, timeout=3.0))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(spawned) == 1, f"只能有一个 Popen，实际 {len(spawned)}"
    assert all(ok for ok, _ in results) and len(results) == 2
    assert not (tmp_path / gate_flow.LAUNCH_LOCK_NAME).exists()


# ---------------------------------------------------------------- 入口全流程
def test_entry_requires_password_even_when_browser_window_exists(guard_env, tmp_path):
    """浏览器已开也必须先过密码；通过后不新开浏览器，只把它推到后台。"""
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 0
    assert guard_env["auth"] == 1              # 密码窗一定出现，没有“已开就放行”
    assert guard_env["foreground"] == 0        # 强制路不再置前免密
    assert guard_env["minimize"] == 1          # 已有窗口推到后台、不关闭
    assert guard_env["launch"] == 0            # 不重复拉起第二个浏览器
    assert guard_env["ensure"] == 1


def test_entry_starts_dead_guard_then_minimizes_existing_browser(guard_env, tmp_path, monkeypatch):
    started = {"n": 0}

    def dead_then_start(data_dir, timeout=gate_flow.GUARD_START_TIMEOUT, progress=None):
        started["n"] += 1
        return True, "started"

    monkeypatch.setattr(gate_flow, "ensure_guard", dead_then_start)
    gate_flow.run_entry(tmp_path)
    assert started["n"] == 1
    assert guard_env["minimize"] == 1
    assert guard_env["launch"] == 0


def test_entry_guard_failure_never_opens_browser(guard_env, tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "ensure_guard", lambda *a, **k: (False, "守门员启动后 20 秒内没有心跳"))
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 3
    assert guard_env["dialog"] == 1
    assert guard_env["launch"] == 0 and guard_env["minimize"] == 0


def test_entry_cancel_does_not_touch_browser(guard_env, tmp_path, monkeypatch):
    monkeypatch.setattr("guard.gate_ui.run_pick_minutes",
                        lambda **k: {"result": "cancel", "reason": "esc"})
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 0
    assert guard_env["launch"] == 0 and guard_env["minimize"] == 0 and guard_env["ensure"] == 0


def test_entry_bad_minutes_cancels(guard_env, tmp_path, monkeypatch):
    """自定义时长越界（<5 分钟）不启动浏览器，也不拉守门员。"""
    monkeypatch.setattr("guard.gate_ui.run_pick_minutes",
                        lambda **k: {"result": "ok", "minutes": 3})
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 0
    assert guard_env["launch"] == 0 and guard_env["ensure"] == 0


def test_entry_sends_picked_minutes(guard_env, tmp_path, monkeypatch):
    """入口选了 1 小时 → 先把预算交给守门员，再放行浏览器。"""
    monkeypatch.setattr("guard.gate_ui.run_pick_minutes",
                        lambda **k: {"result": "ok", "minutes": 60})
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 0
    cmds = guard_env["cmds"]
    limit = [c for c in cmds if c.get("cmd") == "set_watch_limit"]
    assert limit and limit[-1]["minutes"] == 60
    assert any(c.get("cmd") == "auth_unlock" for c in cmds)
    assert guard_env["launch"] + guard_env["minimize"] >= 1


def test_entry_degrade_skips_guard(guard_env, tmp_path):
    rc = gate_flow.run_entry(tmp_path, degrade=True)
    assert rc == 0
    assert guard_env["auth"] == 1
    assert guard_env["ensure"] == 0            # 降级路不起守门员
    assert guard_env["foreground"] == 1        # 已有窗口置前


# ---------------------------------------------------------------- 冷却分流
def test_entry_temporary_cooldown_holds_without_launch(guard_env, tmp_path, monkeypatch):
    """冷却期不开浏览器，但仍要把守门员后台拉回来（且不许借启动清掉冷却）。"""
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (False, "no_response"))
    write_state(tmp_path, quit_at=time.time() + 1200, quit_reason="temporary")
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 3
    assert guard_env["info"] == 1                # 必须明确提示，不许静默放行
    assert guard_env["ensure"] == 1              # 守门员不在 → 必须拉起来
    assert guard_env["ensure_keep"] is True      # 拉起时保留冷却标记
    assert guard_env["launch"] == 0 and guard_env["minimize"] == 0
    hold = [e for e in events(tmp_path) if e.get("type") == "gate_quit_hold"]
    assert hold and hold[-1]["guard_started"] is True


def test_entry_developer_exit_still_autostarts_and_opens_browser(guard_env, tmp_path, monkeypatch):
    """开发者退出只影响当次：下一次入口照常拉起守门员并打开浏览器，不能永久降级。"""
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (False, "no_response"))
    write_state(tmp_path, quit_at=0, quit_reason="developer")
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 0
    assert guard_env["info"] == 0 and guard_env["ensure"] == 1
    assert guard_env["launch"] + guard_env["minimize"] >= 1
    assert not any(e.get("type") == "gate_quit_hold" for e in events(tmp_path))


def test_entry_expired_cooldown_proceeds(guard_env, tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (False, "no_response"))
    write_state(tmp_path, quit_at=time.time() - 60, quit_reason="user_ended")
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 0
    assert guard_env["ensure"] == 1 and guard_env["info"] == 0


def test_entry_quota_cooldown_holds(guard_env, tmp_path, monkeypatch):
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (False, "no_response"))
    write_state(tmp_path, quit_at=time.time() + 600, quit_reason="quota_exhausted")
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 3 and guard_env["ensure"] == 1 and guard_env["ensure_keep"] is True


def test_entry_cooldown_holds_even_when_guard_already_running(guard_env, tmp_path, monkeypatch):
    """冷却期里守门员已经活着（入口拉起的）：第二次点击仍不许放行浏览器。"""
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (True, "tick_age_ms=200"))
    write_state(tmp_path, quit_at=time.time() + 600, quit_reason="temporary")
    rc = gate_flow.run_entry(tmp_path)
    assert rc == 3 and guard_env["info"] == 1
    assert guard_env["ensure"] == 0                # 已经活着，不重复拉
    assert guard_env["launch"] == 0 and guard_env["minimize"] == 0


def test_ensure_guard_keep_cooldown_flag(tmp_path, monkeypatch):
    """冷却期拉起守门员必须带 --keep-cooldown（否则启动即清冷却 = 点两次就绕过）。"""
    monkeypatch.setattr(gate_flow, "send_command", lambda *a, **k: None)
    monkeypatch.setattr(gate_flow, "guard_health", lambda *a, **k: (False, "no_response"))
    monkeypatch.setattr(gate_flow, "acquire_launch_lock", lambda d: True)
    monkeypatch.setattr(gate_flow, "release_launch_lock", lambda d: None)
    spawned: list = []
    monkeypatch.setattr(gate_flow.subprocess, "Popen", lambda cmd, **k: spawned.append(cmd))
    ok, _why = gate_flow.ensure_guard(tmp_path, timeout=0.0, keep_cooldown=True)
    assert ok is False and spawned
    assert "--keep-cooldown" in spawned[0]


def test_sync_quit_marker_keeps_cooldown_when_asked(tmp_path):
    """普通启动清标记；--keep-cooldown 启动原样保留冷却截止时刻。"""
    from guard.app import GuardApp

    store = Store(tmp_path)
    store.save_state({"saved_epoch": 1.0, "machine": {},
                      "quit_at": time.time() + 900, "quit_reason": "temporary"})
    app = GuardApp.__new__(GuardApp)
    app.store = store
    app.quit_at = 0.0
    app.quit_reason = ""
    app._sync_quit_marker(keep=True)
    assert app.quit_at > time.time() and app.quit_reason == "temporary"
    app._sync_quit_marker(keep=False)
    assert app.quit_at == 0.0 and app.quit_reason == ""
