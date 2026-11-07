"""配置：默认值 + 校验 + 读写 JSON。"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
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
    count_when_minimized: bool = True    # 最小化/被遮挡是否继续计时
    absent_end_sec: int = 90             # 浏览器消失多久后判定“本次使用结束”（容忍崩溃重启）
    # 节奏
    interval_min: float = 20.0           # 每 20 分钟打断
    grace_min: float = 5.0               # 5 分钟应急缓冲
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

    def normalized(self) -> "Config":
        c = Config(**asdict(self))
        c.process_names = [p.strip().lower().removesuffix(".exe") for p in c.process_names if p.strip()]
        if not c.process_names:
            c.process_names = list(DEFAULT_PROCESS_NAMES)
        c.interval_min = float(min(max(c.interval_min, 0.05), 600))
        c.grace_min = float(min(max(c.grace_min, 0.05), 120))
        c.extend_options = sorted({int(m) for m in c.extend_options if 1 <= int(m) <= 60}) or [1, 2, 3, 4, 5]
        c.absent_end_sec = int(min(max(c.absent_end_sec, 5), 3600))
        c.window_classes = [w.strip() for w in c.window_classes if w and w.strip()] or list(DEFAULT_WINDOW_CLASSES)
        c.overlay_backend = c.overlay_backend if c.overlay_backend in ("web", "tk") else "web"
        c.overlay_monitor = c.overlay_monitor if c.overlay_monitor in ("all", "primary", "active") else "all"
        c.time_scale = float(min(max(c.time_scale, 0.001), 10.0))
        c.background_blur = float(min(max(c.background_blur, 0.0), 12.0))
        return c

    # ---- 秒级换算（已应用 time_scale）----
    @property
    def interval_sec(self) -> float:
        return self.interval_min * 60.0 * self.time_scale

    @property
    def grace_sec(self) -> float:
        return self.grace_min * 60.0 * self.time_scale

    def extension_sec(self, minutes: int) -> float:
        return float(minutes) * 60.0 * self.time_scale

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg.normalized().to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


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
