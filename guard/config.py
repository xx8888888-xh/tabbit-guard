"""配置：默认值 + 校验 + 读写 JSON。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

CONFIG_VERSION = 1

# 实测：Tabbit Browser 主可执行文件名为 "Tabbit Browser.exe"
DEFAULT_PROCESS_NAMES = ["tabbit browser", "tabbit"]
# 实测：Tabbit 主窗口类名为 Chrome_WidgetWin_1（Chromium 分支通用）
DEFAULT_WINDOW_CLASSES = ["Chrome_WidgetWin_1"]


@dataclass
class Config:
    version: int = CONFIG_VERSION
    # 判定：进程只做预筛，可见窗口才是判据（详见 detect.py 模块注释）
    process_names: list[str] = field(default_factory=lambda: list(DEFAULT_PROCESS_NAMES))
    window_classes: list[str] = field(default_factory=lambda: list(DEFAULT_WINDOW_CLASSES))
    require_window: bool = True          # True = 必须有可见窗口才算“正在使用”
    count_when_minimized: bool = False   # 窗口最小化时是否仍计时（False = 不计时）
    count_when_unfocused: bool = False   # 窗口被遮挡/不在前台时是否仍计时（False = 不计时）
    # 浏览器全屏把提醒页整层压住时：静音 Toast 只留痕，另播一声短提示音（默认开）。
    # 关掉只是不响，留痕/补发照走；系统静音时由系统自己跳过，不改音量。
    fullscreen_beep: bool = True
    # 提示音总开关：打断开始 / 30 秒冷静结束 / 10 分钟休息结束时各响一声（默认开）。
    sound_enabled: bool = True
    # 常驻状态窗：启动时显示；用户关掉后记住，下次不再自动弹（托盘可随时开关）。
    status_window: bool = True
    idle_max_sec: float = 90.0           # 仅用于状态展示（是否在场）；计时只看前台
    media_exempt: bool = True            # 仅用于状态展示；媒体播放不改变前台计时规则
    focus_debounce_sec: float = 1.0      # 前台/活跃判定去抖：连续 1 秒（2 个 0.5s 采样）为同一状态
    absent_end_sec: int = 90             # 浏览器消失多久后判定“本次使用结束”（容忍崩溃重启）
    # 节奏
    interval_min: float = 30.0           # 滑动 60 分钟窗口内累计达到 30 分钟即打断
    window_min: float = 60.0             # 滑动窗口长度（分钟）
    lock_min: float = 10.0               # 强制禁看时长（“继续看 5 分钟”用完后）
    mini_rest_sec: float = 30.0          # 看完立刻强制休息的时长（期间不能续期/继续看）
    cycle_extend_min: float = 5.0        # 每个周期最多可续的总时长（= 继续看 5 分钟）
    grace_min: float = 5.0               # 单次延长上限（与 cycle_extend_min 共同生效）
    extend_options: list[int] = field(default_factory=lambda: [1, 2, 3, 4, 5])
    # 外观
    background_image: str = ""           # 自定义背景（空 = 默认插画）
    background_blur: float = 6.0         # 背景暗化/模糊强度 0–12（0 = 原图）
    theme: str = "cream"
    # 浏览器可执行文件（密码门禁通过后才拉起；空 = 自动发现）。这里不存任何密码字段。
    browser_exe: str = ""
    # 全屏层实现：web = WebView2 + 自包含 HTML（默认）；tk = Pillow 静态图兜底
    overlay_backend: str = "web"
    # 打断层落在哪块屏：all = 整个虚拟桌面（默认）；primary = 主屏；active = 鼠标所在屏
    overlay_monitor: str = "all"
    # 打断前 12 秒预热 WebView2（打断零延迟，但会临时占用 ~100MB、CPU 尖峰）
    prewarm: bool = False
    # 调试/验收：时间缩放（1.0 = 真实时间；0.01 = 20 分钟压缩成 12 秒）
    time_scale: float = 1.0
    autostart_hint: bool = True
    # 开发者退出：只保留后台逻辑（控制通道 overlay_click/key=dev_exit、验收脚本用），
    # 界面上不再渲染按钮，防止使用中随手退出。关掉后连逻辑也拒绝执行。
    dev_exit: bool = True
    # 全屏层不置顶、不抢焦点、不阻断 Alt+Tab（置顶功能已整体移除）。
    # 提醒的可见性靠“把浏览器最小化并按回去”保证，不靠抢 z 序。
    steal_focus: bool = False
    # 打断界面亮出来之后，用户不理它、继续在前台看浏览器多久，就按「我去学习」处理
    # （最小化浏览器 + 5 分钟禁看）。
    interrupt_ignore_sec: float = 30.0
    # 启动自检里的「窗口/全屏两种尺寸真渲染一遍」：默认开；关掉只做静态检查
    render_selfcheck: bool = True

    def normalized(self) -> "Config":
        c = Config(**asdict(self))
        c.process_names = [p.strip().lower().removesuffix(".exe")
                           for p in c.process_names if isinstance(p, str) and p.strip()]
        if not c.process_names:
            c.process_names = list(DEFAULT_PROCESS_NAMES)
        c.interval_min = float(min(max(_finite(c.interval_min, 30.0), 0.05), 600))
        c.window_min = float(min(max(_finite(c.window_min, 60.0), 1.0), 1440))
        c.lock_min = float(min(max(_finite(c.lock_min, 10.0), 0.05), 120))
        c.mini_rest_sec = float(min(max(_finite(c.mini_rest_sec, 30.0), 1.0), 600))
        c.cycle_extend_min = float(min(max(_finite(c.cycle_extend_min, 5.0), 0.05), 120))
        c.grace_min = float(min(max(_finite(c.grace_min, 5.0), 0.05), 120))
        c.idle_max_sec = float(min(max(_finite(c.idle_max_sec, 90.0), 5.0), 7200))
        c.focus_debounce_sec = float(min(max(_finite(c.focus_debounce_sec, 1.0), 0.0), 10.0))
        opts: set[int] = set()
        for m in c.extend_options or []:
            try:
                v = int(m)
            except (TypeError, ValueError, OverflowError):
                continue
            if 1 <= v <= 60:
                opts.add(v)
        c.extend_options = sorted(opts) or [1, 2, 3, 4, 5]
        c.absent_end_sec = int(min(max(_finite(c.absent_end_sec, 90.0), 5), 3600))
        c.window_classes = [w.strip() for w in c.window_classes if isinstance(w, str) and w.strip()] or list(DEFAULT_WINDOW_CLASSES)
        c.overlay_backend = c.overlay_backend if c.overlay_backend in ("web", "tk") else "web"
        c.overlay_monitor = c.overlay_monitor if c.overlay_monitor in ("all", "primary", "active") else "all"
        c.time_scale = float(min(max(_finite(c.time_scale, 1.0), 0.001), 10.0))
        c.background_blur = float(min(max(_finite(c.background_blur, 6.0), 0.0), 12.0))
        c.interrupt_ignore_sec = float(min(max(_finite(c.interrupt_ignore_sec, 30.0), 0.0), 600.0))
        return c

    # ---- 秒级换算（已应用 time_scale）----
    @property
    def interval_sec(self) -> float:
        return self.interval_min * 60.0 * self.time_scale

    @property
    def grace_sec(self) -> float:
        return self.grace_min * 60.0 * self.time_scale

    @property
    def window_sec(self) -> float:
        return self.window_min * 60.0 * self.time_scale

    @property
    def lock_sec(self) -> float:
        return self.lock_min * 60.0 * self.time_scale

    @property
    def cycle_extend_sec(self) -> float:
        return self.cycle_extend_min * 60.0 * self.time_scale

    def extension_sec(self, minutes: int) -> float:
        return float(minutes) * 60.0 * self.time_scale

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite(value, default: float) -> float:
    """JSON 里的 NaN/Infinity 会被 float() 接受但 min/max 失效，这里统一回落默认值。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    return v if math.isfinite(v) else float(default)


def update_config(path: Path, **changes) -> Config:
    """在现有 config.json 上改若干字段并写回（设置窗用；未知字段忽略）。"""
    cfg = load_config(Path(path))
    for key, value in changes.items():
        if hasattr(cfg, key) and key in {f.name for f in fields(cfg)}:
            setattr(cfg, key, value)
    cfg = cfg.normalized()
    save_config(cfg, Path(path))
    return cfg


def load_config(path: Path, problems: list[str] | None = None) -> Config:
    """读取配置；文件缺失/非法 JSON/根不是对象都回落到默认值（不崩）。

    `problems` 用来把原因带回调用方写日志（验收会断言这些原因）。
    """
    if not path.exists():
        return Config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            if problems is not None:
                problems.append("config_invalid: 根节点不是对象")
            return Config()
        known = {f for f in Config.__dataclass_fields__}
        clean = {k: v for k, v in raw.items() if k in known}
        return Config(**clean).normalized()
    except Exception as exc:
        if problems is not None:
            problems.append(f"config_invalid: {type(exc).__name__}: {exc}")
        return Config()


def save_config(cfg: Config, path: Path) -> None:
    """原子写配置：先写同目录临时文件再替换，断电不会留下半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(cfg.normalized().to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def config_signature(path: Path) -> str:
    """配置文件内容指纹（小文件，2 秒读一次可忽略）；文件不存在返回空串。"""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


class ConfigWatcher:
    """轮询配置文件：内容变了就返回新配置，供主程序热更新（不重启）。

    - `baseline()`：把当前内容记为基线（自己写完配置后调用，避免自触发）；
    - `poll(now)`：至少间隔 poll_sec 才检查一次，返回 None 表示没变化。
    """

    def __init__(self, path: Path, poll_sec: float = 2.0, on_error=None) -> None:
        self.path = Path(path)
        self.poll_sec = float(poll_sec)
        self.on_error = on_error
        self._sig = config_signature(self.path)
        self._last = 0.0

    def baseline(self) -> None:
        self._sig = config_signature(self.path)
        self._last = time.monotonic()

    def poll(self, now: float | None = None) -> Config | None:
        now = time.monotonic() if now is None else now
        if now - self._last < self.poll_sec:
            return None
        self._last = now
        sig = config_signature(self.path)
        if sig == self._sig:
            return None
        self._sig = sig
        problems: list[str] = []
        cfg = load_config(self.path, problems)
        if problems:
            # 非法 JSON 不热更新（保留当前配置继续跑），只把原因报给主程序写日志
            if self.on_error:
                try:
                    self.on_error("; ".join(problems))
                except Exception:
                    pass
            return None
        return cfg
