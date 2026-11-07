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

## 5. 密码门禁（2026-11-07，按用户逐条裁定落地）

- **入口层是强制层，进程层是补漏层；任何不确定默认放行。** 入口进程（`--launch-browser`）
  在 `CreateProcess(浏览器)` 之前完成密码校验；`gate_flow.py` 不枚举、不终止任何进程。
- **进程层改为授权票据模型**：内存里 `(单调时间戳, exe 规范化路径, TTL 120s)`；只有
  「新根 + 路径完全一致 + 有效期内 + 父链不含 `--type=`/更新器/崩溃上报」四条同时满足才记
  `gate_ticket_ok`，其余记 `gate_bypass_seen` 并放行。**代码里没有任何杀进程的调用**（宁可漏杀）。
- **无参数 exe = `--launch-browser`**（用户批准）；`--hidden` 专用于自启/托盘。
- **守门员不可用**：默认 fail-closed（不拉起浏览器 + 明确可操作提示）；提供 Shift 降级路，
  它仍然校验密码，只是不启动守门员（`--degrade` 等价，验收用 `TABBIT_GUARD_FORCE_DEGRADE`）。
- **存储**：`%LOCALAPPDATA%\TabbitGuard\gate.dat`，PBKDF2-HMAC-SHA256 / 210000 / 16 字节 salt，
  整段 JSON 用 DPAPI（当前用户）加密；首次写入后 `icacls /inheritance:r /grant:r "%USERNAME%":F`
  并用 `win32security` 复核 DACL 只有当前用户一条完全控制 ACE。
- **状态机**：输错只说“再试一次”、清空输入、不显示剩余次数；连错 5 次冷却 30 秒，
  **只接受单调时钟**（墙钟/RTC 不参与计时）；取消/Esc/关闭/空闲 60 秒直接放弃，0 进程。
- **测试固定值**：假密码（代码内三段拼接，任何文件里都不出现连续明文字节）；真实密码不进入任何文件/提交/报告/日志/命令行。
- **验收**：`tools/acceptance.py` 场景 N（12 步）+ `tests/test_gate_store.py`、
  `tests/test_gate_state.py`；全量 85 步回归与场景 L/M 在门禁之后一起跑。

## 6. 接管与自启（2026-11-07，按用户投诉逐条修）

- **接管的前提是“入口被换掉”**：程序写得再全，只要桌面快捷方式和开机自启还指着
  `Tabbit Browser.exe`，用户就永远走不到密码窗。所以本轮把两件事当成功能的一部分落地。
- **自启选 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`**，值名 `TabbitGuard`，
  命令 `"<TabbitGuard.exe>" --hidden`。不选“登录计划任务”的理由：注册表值就是一行纯文本命令，
  改路径不用重新生成任务定义；也不需要 `schtasks` 的 XML/权限折腾。不选启动文件夹的理由：
  启动文件夹是 .lnk，路径写死在链接里，解析失败时静默不启动，排查成本高。
  **两者都在当前用户作用域内——不碰 HKLM、不触发 UAC。**
  登录只起守门员常驻（`--hidden`，不弹密码窗、不抢浏览器）；用户点快捷方式时才走密码流程。
  安装时顺手删旧版留下的 `启动\Tabbit Guard.lnk`，避免登录起两份。
- **快捷方式 = 包装层**：`--install-shortcut` 把桌面所有目标叶名为 `Tabbit Browser.exe`
  的 `.lnk` 就地改写为 `dist\TabbitGuard\TabbitGuard.exe --launch-browser`（输出 `BEFORE`/`AFTER`
  两行，原目标即留档）。改的是 .lnk 而不是删除再建，用户原来的位置/名字保持不变。
- **`--set-password` 是独立录入路径**：只在 TTY 下 `getpass` 双次确认，管道输入只读一行；
  **不接受 argv / 环境变量 / 文件**，命令里没地方放密码。输出只有状态词。
- **真机全链路** `tools/real_chain.py`：真 .lnk（`os.startfile`）+ 冻结包装层 + **真 TabbitBrowser**
  + 压缩时钟。它有两条硬保护：生产 `gate.dat` 已存在就拒跑（不碰用户的密码）；开跑时已有可见
  Tabbit 窗口就拒跑（不碰用户正在看的窗口）。清理只 `WM_CLOSE` 自己开的窗口，**从不杀进程**。
- **计时缺陷修正（L6）**：关掉打断界面那一下的卡顿（`poll_commands` 阻塞 ~2s）会被记到
  刚授予的延长上，导致“再留 5 分钟”实际只剩 3 秒。修法：动作生效前 `machine.skip_until(now)`
  把界面挡住的这段时间封账；`tick` 的 `self._now = max(self._now, now)` 只进不退。
  新增回归用例 `test_skip_until_does_not_charge_the_stall_before_extend`。
