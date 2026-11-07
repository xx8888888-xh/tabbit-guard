# DECISIONS（本轮授权清单）

> 用户授权：技术路线、测试脚本、时间注入实现与文档由 AI 自行决定；只有
> **改生产默认时长 / 放宽三问阻塞 / 动门禁** 必须停下来先问用户。

## 1. 时间注入与加速（2026-11-07）

- **权威计时**：`guard/clock.py::mono_now()` → `time.monotonic()`（Windows 等价 GetTickCount64/QPC）。
  20 分钟间隔、5 分钟应急、延长 1~5 分钟、打断冷却一律用它；墙钟只用于事件时间戳与日期。
- **生产默认不变**：`Config.interval_min=20`、`grace_min=5`、`time_scale=1.0`。
  守门断言：`tests/test_config.py::test_production_defaults_are_20_and_5`。
- **验收加速**：只往各场景自己的 `config.json` 写 `time_scale`，例如 20 秒代表 20 分钟
  （`time_scale = 20/1200`，1 分钟 = 1 秒）。不改生产代码里的默认值。
- **时钟跳变**：`clock.detect_jump()` 比较「墙钟增量 − 单调增量」，超过 60 秒判定为跳变。
  只写 `clock_jump` 事件（方向/增量/当时的阶段与累计秒数），**不打断、不清零**；
  验收可用 `clock_jump` 控台命令注入（仅 `--test-mode`）。
- **跨天统计**：`Store.summary(date)` 每次从 `events.jsonl` 聚合本地日历日；
  日期重复不会清零（`tests/test_clock.py::test_same_date_repeated_does_not_reset_stats`）。

## 2. 验收脚本

- `tools/acceptance.py`：一条命令跑完整剧本；场景 L（时间压缩剧本）、场景 M（时钟跳变）
  只加验收，不影响生产路径。默认 3 轮 + 9 个既有场景，`--only L,M` 可单跑。
- 验收断言读状态/窗口几何/落盘账本（行为），不比对日志字符串。

## 3. 文档

- `README.md`、`docs/*.txt` 由 AI 维护；事实性数字（测试数、步骤数、包体积）以实跑输出为准。

## 4. 必须回问用户的三件事

1. 改生产默认时长（20 分钟 / 5 分钟 / 延长档位）。
2. 放宽三问阻塞（允许未答题退出）。
3. 动门禁（密码机制、进程层拦截、守护范围）。
