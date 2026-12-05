"""检测层单测：进程只做预筛、可见窗口才是判据、多实例去重、最小化、关窗后进程常驻。"""
from __future__ import annotations

from guard.config import Config
from guard.detect import ProcessSample, WindowSample, evaluate, normalize_process_name

TABBIT = "Tabbit Browser.exe"
MAIN = 100


def procs(n=1, name=TABBIT):
    """n 个浏览器进程：第 1 个是主进程，其余是 renderer 之类的子进程。"""
    return [ProcessSample(pid=MAIN + i, name=name, parent=MAIN if i else 0) for i in range(n)]


def wins(n=1, minimized=False, cls="Chrome_WidgetWin_1"):
    return [WindowSample(hwnd=10 + i, pid=MAIN, title="哔哩哔哩 - Tabbit", cls=cls, minimized=minimized)
            for i in range(n)]


def test_normalize_name():
    assert normalize_process_name("Tabbit Browser.exe") == "tabbit browser"
    assert normalize_process_name("  TABBIT BROWSER  ") == "tabbit browser"


def test_no_process():
    p = evaluate([], wins(), Config())
    assert p.detected is False and p.counts is False and p.reason == "进程不存在"


def test_running_with_window():
    p = evaluate(procs(), wins(), Config())
    assert p.detected and p.counts
    assert p.window_count == 1
    assert p.title.endswith("Tabbit")


def test_process_without_window_is_closed():
    """关掉所有窗口后进程仍常驻（实测 1 小时后还在）→ 必须判定为已关闭、停止计时。"""
    p = evaluate(procs(9), [], Config())
    assert p.running is True          # 预筛仍 True
    assert p.detected is False        # 但没有窗口 = 不在看
    assert p.counts is False
    assert "无可见窗口" in p.reason


def test_child_processes_do_not_create_window():
    """renderer 子进程有窗口也算（窗口按 pid 归属判定），但实例数仍为 1。"""
    p = evaluate(procs(9), wins(), Config())
    assert p.detected is True
    assert p.instances == 1           # 9 个进程 → 1 个主进程
    assert len(p.pids) == 9


def test_instances_dedup_two_browsers():
    two = procs(3) + [ProcessSample(pid=200, name=TABBIT), ProcessSample(pid=201, name=TABBIT, parent=200)]
    w = wins(1) + [WindowSample(hwnd=20, pid=200, title="另一个窗口 - Tabbit", cls="Chrome_WidgetWin_1")]
    p = evaluate(two, w, Config())
    assert p.detected is True
    assert p.instances == 2           # 两个主进程（但 counts 依然是布尔量，只算一份）
    assert p.counts is True


def test_other_window_class_filtered():
    p = evaluate(procs(), wins(cls="NotTabbitWindow"), Config())
    # 类名过滤没命中时退回“任意可见窗口”兜底（升级换类名也不至于完全失效）
    assert p.detected is True


def test_window_of_unrelated_process_ignored():
    p = evaluate(procs(), [WindowSample(hwnd=99, pid=2024, title="Chrome 窗口", cls="Chrome_WidgetWin_1")],
                 Config())
    assert p.detected is False and p.counts is False


def test_running_without_window_when_not_required():
    p = evaluate(procs(), [], Config(require_window=False))
    assert p.detected is True and p.counts is True


def test_minimized_not_counted_by_default():
    p = evaluate(procs(), wins(minimized=True), Config())
    assert p.detected and p.all_minimized and p.counts is False
    assert p.reason == "窗口已最小化"


def test_minimized_configurable():
    # 真实桌面里最小化的窗口不可能是前台，所以打开开关后不能再去要求 foreground
    p = evaluate(procs(), wins(minimized=True), Config(count_when_minimized=True), foreground_pid=2024)
    assert p.detected is True and p.all_minimized is True and p.foreground is False
    assert p.counts is True


def test_unfocused_browser_not_counted():
    """浏览器不在前台（用户在别的窗口）→ 不计时。"""
    p = evaluate(procs(), wins(), Config(), foreground_pid=2024)
    assert p.detected is True and p.counts is False
    assert p.reason == "浏览器不在前台"


def test_only_foreground_window_counts():
    """计时口径：只看浏览器是否在前台；后台/最小化暂停，前台继续（空闲不影响）。"""
    cfg = Config()
    # 前台 → 算（即使手一直不动）
    assert evaluate(procs(), wins(), cfg, foreground_pid=MAIN, idle_sec=3).counts is True
    # 在后台（别的程序在前台）→ 不算
    assert evaluate(procs(), wins(), cfg, foreground_pid=2024, idle_sec=3).counts is False
    # 最小化 → 不算（哪怕 foreground 未知时按“是”处理）
    assert evaluate(procs(), wins(minimized=True), cfg, foreground_pid=MAIN, idle_sec=3).counts is False
    # 前台但长时间无输入（看视频/挂机）→ 仍然算
    assert evaluate(procs(), wins(), cfg, foreground_pid=MAIN, idle_sec=120).counts is True


def test_unfocused_configurable():
    """打开“被遮挡（不在前台）时继续计时”后，浏览器不在前台也累计（与面板开关一致）。"""
    p = evaluate(procs(), wins(), Config(count_when_unfocused=True), foreground_pid=2024)
    assert p.detected is True and p.foreground is False and p.counts is True


def test_idle_foreground_still_counts():
    """新口径：前台就是计时依据，空闲 120 秒不再停表。"""
    p = evaluate(procs(), wins(), Config(), foreground_pid=MAIN, idle_sec=120)
    assert p.counts is True
    assert p.reason == "正常"


def test_idle_but_media_playing_counts():
    """看视频手不动：前台仍然计时（媒体开关不再参与判定）。"""
    p = evaluate(procs(), wins(), Config(), foreground_pid=MAIN, idle_sec=150, media_playing=True)
    assert p.counts is True


def test_media_exempt_setting_does_not_change_counts():
    p = evaluate(procs(), wins(), Config(media_exempt=False), foreground_pid=MAIN,
                 idle_sec=150, media_playing=True)
    assert p.counts is True


def test_focus_debounce_defaults():
    cfg = Config().normalized()
    assert cfg.focus_debounce_sec == 1.0
    assert cfg.idle_max_sec == 90.0
    assert cfg.media_exempt is True
    assert cfg.window_min == 60.0 and cfg.lock_min == 10.0 and cfg.cycle_extend_min == 5.0
    assert cfg.dev_exit is True


def test_multiple_windows_count_once():
    p = evaluate(procs(4), wins(4), Config())
    assert p.window_count == 4
    assert p.counts is True


def test_other_process_ignored():
    p = evaluate([ProcessSample(pid=1, name="chrome.exe")], wins(), Config())
    assert p.detected is False


def test_custom_process_names():
    cfg = Config(process_names=["Tabbit", "tabbit browser"])
    assert evaluate(procs(name="TABBIT.EXE"), wins(), cfg).detected is True


def test_config_normalized():
    cfg = Config().normalized()
    assert cfg.process_names == ["tabbit browser", "tabbit"]
    assert cfg.window_classes == ["Chrome_WidgetWin_1"]


def test_live_tabbit_sample_if_running():
    """本机真实探测（Tabbit 没开时跳过）：验证实测进程名/窗口类名可用。

    注意：窗口全部关掉后，Tabbit 主进程 + 子进程仍常驻（实测 1 小时后仍在），
    此时 detected 必须为 False —— 这正是「进程=预筛、窗口=判据」的意义。
    """
    import pytest

    from guard import detect as D

    cfg = Config()
    samples = D.sample_processes()
    if not any(D.normalize_process_name(p.name) in cfg.process_names for p in samples):
        pytest.skip("本机当前没有运行 Tabbit Browser")
    p = D.detect(cfg)
    assert p.running is True
    assert p.instances >= 1
    if p.detected:
        assert p.title
    else:
        assert "无可见窗口" in p.reason or "最小化" in p.reason
