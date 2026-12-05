"""进程补漏：PID 复用与 known 集合裁剪。"""
from __future__ import annotations

from types import SimpleNamespace

import guard.procwatch as procwatch
from guard.detect import ProcessSample


def _cfg():
    return SimpleNamespace(process_names=["Tabbit Browser.exe"])


def test_known_pids_are_pruned_so_reused_pid_is_seen_again(monkeypatch):
    """浏览器进程退出后 PID 被复用：旧的 known 只增不减会把新根进程当“祖父”漏掉。"""
    watch = procwatch.ProcWatch(_cfg())
    snapshots = [
        [ProcessSample(pid=10, name="Tabbit Browser.exe", exe=r"C:\Tabbit\Tabbit Browser.exe")],
        [],  # 浏览器退出：known 里的 10 必须被裁掉
        [ProcessSample(pid=10, name="Tabbit Browser.exe", exe=r"C:\Tabbit\Tabbit Browser.exe")],
    ]
    calls = {"i": 0}

    def fake_sample():
        i = min(calls["i"], len(snapshots) - 1)
        calls["i"] += 1
        return snapshots[i]

    monkeypatch.setattr(procwatch, "sample_processes", fake_sample)
    events: list[dict] = []
    for _ in range(len(snapshots)):
        events.extend(watch.observe(now=1.0))

    assert len(events) == 2
    assert all(e["type"] == "gate_bypass_seen" for e in events)
    assert [e["pid"] for e in events] == [10, 10]
