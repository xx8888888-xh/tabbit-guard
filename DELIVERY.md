# TabbitGuard 交付说明

> 本轮只补文档：**没有改动任何程序行为、没有改系统设置、没有置顶任何真实窗口、没有读取或删除密码文件**。
> 核对时间：2026-11-08 14:28（本机时间）。
> 事实来源：仓库代码 + 本机只读查询 + 已有实测截图/日志。文档与代码冲突时，**一律以代码为准**，差异集中记在第 4 节。

---

## 1. 交付物在哪、怎么跑

| 项目 | 位置 / 命令 |
|---|---|
| 固定安装目录（当前用户级，不需要管理员） | `%LOCALAPPDATA%\Programs\TabbitGuard\` |
| 主程序 | `TabbitGuard.exe`（无控制台；无参数双击 = `--launch-browser`） |
| 双击入口 | `run_guard.bat` |
| 数据目录 | `%APPDATA%\TabbitGuard\`（config/state/events/quiz/logs） |
| 密码摘要 | `%LOCALAPPDATA%\TabbitGuard\gate.dat`（不入库、不进分发包） |
| 源码启动 | `.\.venv\Scripts\python.exe run.py` |

当前安装目录实测（2026-11-08 12:05 构建）：`TabbitGuard.exe` 7,519,585 字节，`assets\guard-screen.html` 246,422 字节，
`使用说明.txt` 4,567 字节，`第三方组件与许可.txt` 558 字节。

> 分发目录里的 `使用说明.txt` 仍是旧口径（写“连续看 20 分钟”“启动文件夹自启”“最小化是否计时”）。
> 本轮只改仓库文档，**没有改分发目录**；以本文件与代码为准。

---

## 2. 五条必须写清的交付事实

### 2.1 锁屏期间守门员不计时（计时暂停）

- 监听：`guard/syspower.py` 用顶层隐藏窗口订阅 `WM_POWERBROADCAST`（休眠/唤醒）和
  `WM_WTSSESSION_CHANGE`（锁屏/解锁），映射为 `lock / unlock / suspend / resume`。
- 行为：`guard/app.py::apply_power_event` 收到 `lock` 或 `suspend` 后置 `suspended=True`，
  `tick` 传入的 `present=False`，观看秒数不再累加；同时写入 `system_pause` 事件。
  收到 `unlock` / `resume` 后清掉暂停状态并写入 `system_resume`，**从暂停处继续**。
- 结论：**锁屏 30 分钟不会多算 30 分钟，也不会重置当前计时窗口**。
- 另有单次 tick 封顶 5 秒（`guard/machine.py::MAX_DT`），休眠造成的时钟大跳不会被补记。
- 证据：`tests/test_syspower.py`、`docs/acceptance.txt` 步骤 2a 与场景 I。

### 2.2 开机自启 = HKCU Run，值名 `TabbitGuard`，类型 `REG_SZ`

- 位置：`HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Run`
- 值名：`TabbitGuard`
- 类型：`REG_SZ`（`run.py::_autostart` 使用 `winreg.REG_SZ` 写入）
- 登录命令：`"<安装目录>\TabbitGuard.exe" --hidden --auto`
  - `--hidden`：只驻留托盘，不弹密码窗、不抢浏览器；
  - `--auto`：自启/后台拉起的兼容标记；**不再参与启动判定**，上一次退出原因（含开发者退出）只影响当次，登录自启照常拉起。
- 安装：`& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --install-autostart`
  （源码：`.\.venv\Scripts\python.exe run.py --install-autostart`）
- 卸载：`& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --uninstall-autostart`
  - 只删除 `TabbitGuard` 这一个 Run 值；**不删** `gate.dat`、数据目录、桌面快捷方式。
  - 值本来不存在时输出“没有找到自启项（本来就是关的）”，退出码 0。
- 只读核对：

  ```powershell
  $k = Get-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
  $k.GetValueKind('TabbitGuard')   # String = REG_SZ
  $k.GetValue('TabbitGuard')
  ```

  本机实测当前值：
  `"C:\Users\xx\AppData\Local\Programs\TabbitGuard\TabbitGuard.exe" --hidden --auto`
- 安装时会顺手删除旧版启动文件夹快捷方式 `启动\Tabbit Guard.lnk`，避免登录起两份。

### 2.3 首选自启方式是管理员 PowerShell 注册开机自检计划任务；建不上时用 Run 键

**首选（运维口径，需管理员权限，手工一次）**：注册“登录后延迟 60 秒执行 `tools\boot_selfcheck.ps1`”的计划任务。
它只做开机自检、执行完即退出：确认守门员进程是本次开机拉起的、控制通道能应答、计时心跳（`tick_age_ms`）在走。
退出码 `0=通过 / 2=失败`，记录写到 `%APPDATA%\TabbitGuard\logs\boot-selfcheck.jsonl`（失败另写 `boot-selfcheck-failures.log`）。

**交付结论：首选 = 管理员 PowerShell 注册开机自检计划任务；计划任务建不上 = Run 键替代。**
（Run 键的具体写法见 2.2；两条方式的现状限制见本节末尾的“代码现状”。）

```powershell
# 管理员 PowerShell，手工执行一次（本轮未执行，未改任何系统设置）
$script = '<项目目录>\tools\boot_selfcheck.ps1'   # 注意：分发目录当前不带 tools\
$action  = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument ('-NoProfile -ExecutionPolicy Bypass -File "{0}" -Quiet -StartDelaySec 60' -f $script)
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName 'TabbitGuardBootSelfCheck' `
  -Action $action -Trigger $trigger -RunLevel Highest `
  -Description 'TabbitGuard 登录后自检：进程/控制通道/计时心跳'
```

核对：

```powershell
Get-ScheduledTask -TaskName 'TabbitGuardBootSelfCheck' | Get-ScheduledTaskInfo
Get-Content "$env:APPDATA\TabbitGuard\logs\boot-selfcheck.jsonl" -Tail 1
```

**计划任务建不上时（组策略禁止、权限不足、任务计划服务异常）**：放弃“开机自检”这一层，
退回最简的 Run 键自启（第 2.2 节），只保证守门员随登录起来，不做自检。

> 代码现状（必须知道）：仓库和安装包里**没有任何注册计划任务的命令**，`--install-autostart` 只写 Run 值；
> `boot_selfcheck.ps1` 还把“Run 值存在”作为通过条件之一（缺失记 `REG_MISSING` 并判 FAIL）。
> 因此**计划任务不能替代 Run 值**：要让自检通过，Run 值必须照样安装；计划任务只是额外的自检层。
> 本轮没有执行上面的注册命令。

### 2.4 已知不可感知场景：F11 / `--start-fullscreen` 独占全屏

在该机器上实测（2026-11-08）：浏览器进入 F11 / `--start-fullscreen` 独占全屏后，
**现有三条提醒通道全部不可靠**，提醒可能完全不被用户感知：

| 通道 | 代码事实 | 实测结果 |
|---|---|---|
| 非置顶弹层 | 默认 `overlay_topmost=False`、`steal_focus=False`（`guard/config.py:59,64`）；不置顶时 `_restore_focus` 把前台还给原窗口，`_enforce_loop` 每秒只“降级 + 读状态”、不抢前台（`guard/ui/web_host.py:398-438`） | 弹层 z 序低于 topmost 的独占全屏浏览器，**全程被浏览器盖住**，按钮点击也落到浏览器上；`tools/acceptance.py` 场景 G 已按默认非置顶如实记录（`overlay_z > competitor_z`，截图 `docs/fullscreen-overlay-covered.png`） |
| 托盘气泡 | 打断时仍会 `_notify`（`guard/app.py:614`，`pystray.icon.notify`） | 本机**窗口态与全屏态都完全不可见**，不能当兜底通道 |
| `FlashWindowEx` | 代码闪的是**自己的覆盖层窗口**（`guard/ui/web_host.py:409-422`；tk 兜底 `guard/ui/overlay.py:72,171` → `guard/winutil.py:262-280`） | 对浏览器主窗口实测**只有 1 帧瞬态变化**，不是预期的多次闪烁；全屏下任务栏被覆盖，同样看不见 |

结论与证据：

- 独占全屏时，`docs/f11-int-*.png` 系列整屏截图中**没有出现提醒层**；`docs/f11-base-*.png` 是未打断的基线；
  `docs/f11-edge-*.png` 是边界时序；`docs/notify2-*.png` 是托盘气泡逐帧取证（始终未见气泡）。
- 代码里曾有“方案 A”：`overlay_topmost_fullscreen_sec` 由 `guard/app.py` 在打断时调用
  `winutil.exclusive_fullscreen_check`，只在“窗口矩形覆盖整屏 + 窗口类名白名单 + 任务栏不可见”
  三项同时成立时，把弹层临时置顶 N 秒。**该功能已按用户要求整体移除**（2026-11-09）：
  置顶会抢 z 序/焦点、打扰用户正常使用电脑。现在改为提醒/锁定期间**持续把浏览器最小化并按住**
  （只最小化，绝不关进程/关窗口），用户确认可查看后解除；提醒层本身非置顶、不抢焦点。
- 交付时请如实告知使用者：**需要可靠提醒时，请用窗口态或普通最大化，不要用 F11 / 独占全屏。**
- 本次实测只覆盖“独占全屏 + 默认非置顶”；普通窗口之间的遮挡按系统 z 序，不做“一定可见”的保证。

### 2.5 `--set-password` 必须用户本人执行；`gate.dat` 不由交付流程生成

- 只能由用户本人在终端执行：

  ```powershell
  & "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --set-password
  # 源码等价： .\.venv\Scripts\python.exe run.py --set-password
  ```

- 只从 stdin 读：TTY 下 `getpass` 无回显、输两遍确认；管道输入只读一行。
  **不接受 argv / 环境变量 / 文件**传入密码；命令里没有地方能放明文密码。
- 写入 `%LOCALAPPDATA%\TabbitGuard\gate.dat`：PBKDF2-HMAC-SHA256 / 210,000 次 / 16 字节随机 salt，
  整段 JSON 再用当前用户 DPAPI 加密，并用 `icacls` 收紧 ACL、回读复核。
  输出只有“已写入/ACL/回读校验”，不打印、不落盘明文。
- 交付口径：**仓库和分发目录都不带 `gate.dat`**（`.gitignore` 已排除 `gate.dat` / `gate.dat.tmp`）；
  不替用户设密码，不预置默认密码。第一次点入口时由用户自己设。
- 忘记密码：退出程序 → 删除 `%LOCALAPPDATA%\TabbitGuard\gate.dat` → 下次点入口重新设置。
  换用户/换机器 DPAPI 解不开，等同“未设置”，不会把人锁死。
- 本机核对结果（与“当前故意不存在”不符，按实测记录）：
  2026-11-08 14:28 查询到 `%LOCALAPPDATA%\TabbitGuard\gate.dat` **实际存在**，
  390 字节，最后写入 2026-11-08 08:59:09。
  该文件属于当前用户的密码摘要；本轮**未读取内容、未删除、未改动**。
  交付文档仍按“不预置、不随包分发”的口径执行。

---

## 3. 现在的有效计时口径（交付前必须知道，和旧文档不一样）

代码实际（`guard/config.py` + `guard/machine.py`）：

- **滑动 60 分钟窗口**：只统计 `[now-3600s, now]` 内的有效观看；窗口内累计 **> 1200 秒（20 分钟）** 才打断。
  两小时里只看 20 分钟（任意 60 分钟窗口都不超 1200 秒）不触发；一小时窗口内看满 21 分钟触发。
- **有效观看**：浏览器根窗口在**前台** + 最近 90 秒有键鼠输入（或媒体正在播放，`media_exempt=True`）
  + 未锁屏未休眠；`focus_debounce_sec=1.0` 去抖。
  默认 **最小化不计时、不在前台不计时**（`count_when_minimized=False`、`count_when_unfocused=False`）。
- **账本跨会话保留**：短暂离开 <90 秒或关窗再开，仍用同一个 60 分钟窗口；
  只有自然用满 20 分钟触发打断，才清空窗口从 0 起算。
- **续期**：每次延长 ≤5 分钟；每个 20 分钟周期最多续 5 分钟（机器层 `cycle_cap_sec`，配置项 `cycle_extend_min`）。
- **「我去学习」**：进入 `locked` 5 分钟禁看期，浏览器只最小化不关闭；期内点开浏览器会看到倒计时/续期页。
- **打断后不理它**：界面显示后 30 秒内浏览器仍在前台继续看，按「我去学习」处理
  （最小化浏览器 + 5 分钟锁定），事件 `interrupt_ignored`。
- 计时全部走单调时钟（`guard/clock.py`）；墙钟跳变只记 `clock_jump`，不打断、不清零。

---

## 4. 文档与代码一致性核对（冲突以代码为准）

核对对象：`README.md`、`DECISIONS.md`（任务里写的 `docs/DECISIONS.md` 实际不存在，仓库根目录才是 `DECISIONS.md`）。

| # | 文档说法 | 代码实际（以此为准） | 影响 |
|---|---|---|---|
| 1 | `docs/DECISIONS.md` 路径 | 实际是根目录 `DECISIONS.md`；`docs/` 下没有该文件 | 路径错误 |
| 2 | README §2/§3：固定 20 分钟，从“上次打断结束”重新起算 | 滑动 60 分钟窗口内累计 >1200 秒才打断；跨会话保留，只有自然打断才清窗口（`guard/machine.py:11-22`） | **核心口径已变**，旧文“20 分钟周期”会误导 |
| 3 | README:3/109：只要浏览器开着就计时、最小化默认继续计时（`count_when_minimized=true`） | 默认 `False`；且要求前台 + 90 秒内有输入/媒体在播（`guard/config.py:26-30`） | 旧文会把“最小化/切走不计时”说反 |
| 4 | README:141/403、§7：全屏层置顶、每秒 `HWND_TOPMOST` 重申、抢焦点、盖住任务栏 | 置顶功能已整体移除：`overlay_topmost` / `overlay_topmost_fullscreen_sec` / `HWND_TOPMOST` 全部不存在；`steal_focus=False`；提醒期间持续最小化浏览器并按住（`guard/app.py` 的 `_suppress_scan`） | **行为已改为非置顶 + 最小化浏览器** |
| 5 | README:202：Run 命令 `"<exe>" --hidden` | 实际 `"<exe>" --hidden --auto`（`run.py:289-300`）；`tools/verify_reinstall.ps1:15,403` 也要求含 `--auto` | 少了 `--auto` 会导致退出冷却/防复活判断失效，验收也会判红 |
| 6 | README:211：源码自启写 `pythonw + run.py --hidden` | 实际同样带 `--auto`（`run.py:297-300`） | 同上 |
| 7 | README 功能表：没有「我去学习 5 分钟锁定」、30 秒无视提醒、四类退出冷却 | 代码都有：`lock_min=5`、`interrupt_ignore_sec=30`、`guard/cooldown.py` 四类 `quit_reason` 分流 | 旧功能表不完整 |
| 8 | README §4 架构清单 | 缺 `clock.py`、`cooldown.py`、`paths.py`、`selfcheck.py`、`diagnostics.py`、`gate_flow/gate_store/gate_ui` 等已落地模块 | 清单过期 |
| 9 | README:144：未答三问不能退出；ESC/Alt+F4 被拦 | 仍成立；`dev_exit` 逻辑保留（`guard/config.py`，默认 `True`），供控制通道 `overlay_action(key=dev_exit)` / 验收脚本使用；**界面已不再渲染“开发者退出”按钮**，防止使用中随手退出 | 开发口只走控制通道，需 `--test-mode` |
| 10 | README §6.2：验收通过数/统计 | 数字来自历史存档；本轮未重跑，且验收脚本已新增“默认非置顶/被遮挡”分支（`tools/acceptance.py:1103-1121`） | 旧数字不可当本轮结论 |
| 11 | DECISIONS §1：只讲 20 分钟与时间注入，未提滑动窗口 | 已改为 60 分钟滑动窗口（同 #2） | DECISIONS 过期 |
| 12 | DECISIONS:59-64：选择 Run 键、明确“不选登录计划任务” | 交付口径改为“首选管理员 PowerShell 注册开机自检计划任务，建不上退 Run”（2.3）；**产品代码仍只有 Run**，且自检以 Run 为通过条件 | 文档口径与代码实现不一致，已如实记录 |
| 13 | README §3.5 两个“3.5”（设置密码、数据落盘） | 章节号重复 | 仅排版问题 |
| 14 | 任务口径：`gate.dat` 当前故意不存在 | 本机实测存在（390 字节，2026-11-08 08:59:09）；仓库/分发包确实不带 | 见 2.5，按实测记录，未动文件 |
| 15 | README:40：“58 KB 的原生启动器” | 安装目录 `TabbitGuard.exe` 实测 7,519,585 字节（PyInstaller onedir） | 体积描述过期 |
| 16 | README:388：`guard-screen.html` “238,318 字节” | 安装目录实测 246,422 字节 | 字节数过期（不影响行为） |

**本轮核对到的其余一致项**（与交付五条直接相关，已逐条对过代码）：

- `--set-password` 只读 stdin、无回显、不接受 argv/env/文件（`run.py:82-121`）。
- PBKDF2-HMAC-SHA256 / 210000 次 / 16 字节 salt / 32 字节派生 + DPAPI + ACL 复核（`guard/gate_store.py:22-28,201-202`）。
- 锁屏/休眠暂停计时（第 2.1 节）。
- Run 值位置/值名/REG_SZ；卸载用 `--uninstall-autostart`。

> 其余章节（界面降级、诊断包脱敏、三问阻断细节）本轮没有逐条重验，不作为本次交付结论；
> 需要时按对应测试与 `docs/acceptance.txt` 现场复核。

---

## 5. 交付前只读核对清单

```powershell
# 1) 程序在跑、控制通道应答（只读）
& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --probe     # 实时打印状态，Ctrl+C 退出

# 2) 自启登记（只读，不改）
$k = Get-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$k.GetValueKind('TabbitGuard'); $k.GetValue('TabbitGuard')

# 3) 开机自检记录（只读）
Get-Content "$env:APPDATA\TabbitGuard\logs\boot-selfcheck.jsonl" -Tail 1
Get-ScheduledTask -TaskName 'TabbitGuardBootSelfCheck' -ErrorAction SilentlyContinue

# 4) 独立验收（不启动/不停止守门员；只发 status）
powershell -NoProfile -ExecutionPolicy Bypass -File tools\verify_reinstall.ps1
```

注意：`verify_reinstall.ps1` 第 8 项现在校验的是“**不置顶**”（运行期窗口不带 topmost），
这是当前设计（置顶功能已整体移除），不是缺陷。

---

## 6. 交付边界（本轮没做的事）

- 没有改任何 `.py` / `.html` / 注册表 / 任务计划 / 窗口置顶状态。
- 2.4 的独占全屏不可感知问题已改为“提醒期间把浏览器最小化并持续按住”解决（不再置顶、不抢焦点）；
  方案 A 的临时置顶代码与配置已全部移除。
- 没有重打包；安装目录仍是 2026-11-08 12:05 的构建。
- 没有重跑 pytest / acceptance；文中测试数字均标注为历史存档。
- 没有读取、删除、替换 `gate.dat`；没有替用户设置密码。
