# 全屏浏览器下的“可感知提醒”通道调研

- 日期：2026-11-08
- 环境：Windows 10 Pro 22H2 · 10.0.19045.7184 · 单/多显示器待记录
- 性质：**纯调研**。本文未实施任何 POC、未改任何配置、未触碰系统设置；所有结论均为只读分析 + 官方文档 + 本仓库既有实测证据。
- 关联证据（同目录）：[f11-kiosk/](./f11-kiosk)、[f11-flash-tb-0.png](./f11-flash-tb-0.png)、[notify2-0..8.png](./notify2-0.png)、[fullscreen-overlay-covered.png](./fullscreen-overlay-covered.png)、[acceptance-topmost-fullscreen.md](./acceptance-topmost-fullscreen.md)（方案 A 失败记录，已废弃）

---

## 0. 结论（TL;DR）

推荐 **“系统级 Toast + 自有 AUMID”**，并设计三档降级：

1. **非全屏**：普通 Toast（默认静音，符合产品默认不打扰）。
2. **检测到全屏**（`SHQueryUserNotificationState` 为 `QUNS_BUSY` / `QUNS_RUNNING_D3D_FULL_SCREEN`，或前台窗口覆盖整屏 + 任务栏不可见）：
   - 先调 `ToastNotificationManager.IsUrgentScenarioSupported()`；
   - 可用 → `Scenario = "urgent"`（文档称可绕过专注助手/DND，**本机 19045 的第三方可用性为关键待验假设**）；
   - 不可用 → `Scenario = "reminder"` + 静音 + 至少一个按钮（停留屏上直到用户处理）。
3. **仍被抑制**：Toast 仍会进通知中心留痕；退出全屏后补发普通 Toast；可选自播音频（不依赖通知音，本机 `ALLOW_NOTIFICATION_SOUND=0`）。

推荐理由：它工作在 **Shell 通知层**，与任务栏、窗口 z 序、前台焦点全部解耦，因此对 `F11` / `--start-fullscreen` / `--kiosk` 表现一致；**不置顶、不抢焦点、不改系统设置、无需签名/管理员**（桌面 AUMID 路径）；且投递结果可被 `History.GetHistory` / UIA 观测，便于验收。

最大的未知：`urgent` 在 Windows 10 19045 上对 **非打包 Win32 进程**是否真的突破“使用全屏应用时”的专注助手自动规则。文档存在版本/门控歧义，必须按 §6 实测确认，不能直接写进产品承诺。

### 0.1 最终落地（2026-11-09 更新）：取消置顶，改为“把浏览器最小化并按住”

- **放弃置顶**（含本文 §2.1 提到的“全屏时临时置顶”方案 A）。原因：置顶会抢 z 序与前台焦点，
  打断用户正常使用电脑；用户随后明确要求取消这个功能。因此 `overlay_topmost` /
  `overlay_topmost_fullscreen_sec` / `set_topmost_seconds` / `_apply_fullscreen_topmost` /
  `_want_top` 与 `--topmost` 参数已从代码与配置中**整体移除**（不是默认值改 false）。
- **新机制**：提醒/锁定期间（`phase=interrupt` / 锁定层在屏时）持续压制浏览器——检测到浏览器窗口
  被还原、被重新拉到前台、或新开顶层窗口，就再次最小化；**只最小化，绝不关进程/关窗口、
  不发 `WM_CLOSE`、不杀进程**。用户确认“可以查看了”（走原有延长/密码/三问路径）后解除压制。
- 压制扫描只在提醒/锁定期间启用（200ms 一次），非提醒时段完全不碰用户窗口；同一窗口的压制动作
  做 0.4s 重试节流 + 2s 日志节流，幂等可重入，不会刷事件风暴。
- 提醒层本身仍是非置顶、不抢焦点，文字/按钮照常可点；可见性由“浏览器被按下去后桌面自然露出提醒页”
  保证，不退回托盘气泡/闪任务栏这类弱提示。证据：真机事件日志中的 `browser_suppress*` /
  `reminder_shown` 与同批截图。

---

## 1. 问题与约束

- 场景：浏览器独占全屏（Chrome/Edge 的 `F11`、`--start-fullscreen`，以及更极端的 `--kiosk`）。
- 目标：第三方常驻进程（本仓库 `guard`）在不干扰用户、不夺取前台的前提下，让用户**可感知**地收到提醒。
- 硬约束（来自任务）：
  1. **不许置顶真实窗口**：不使用 `WS_EX_TOPMOST` / `HWND_TOPMOST` 压制浏览器，也不改变浏览器自身窗口状态与 z 序。
  2. **不许改系统设置**：不写专注助手、通知总开关、`SPI_SETFOREGROUNDLOCKTIMEOUT`、UIAccess 等任何系统级配置。
  3. 纯调研，本文不落地代码。

补充事实（只读注册表确认）：本机 `NOC_GLOBAL_SETTING_TOASTS_ENABLED` 未显式关闭（默认开），但 `NOC_GLOBAL_SETTING_ALLOW_NOTIFICATION_SOUND = 0`（通知声音已被关闭）——任何依赖“通知音”的方案在本机天然失效。

---

## 2. 为什么已知三条通道全废（机理）

### 2.1 非置顶弹层被盖（competitor=7 / overlay=8）

- Chromium 全屏在 `ui/views/win/fullscreen_handler.cc` 里用 `SetWindowPos(..., SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)`，**不设 `WS_EX_TOPMOST`**；同时调用 `ITaskbarList2::MarkFullscreenWindow` 通知 Shell“我全屏了”。
- Shell 收到后把任务栏压到屏幕外/不可见，并把该前台全屏窗口维持在**普通 z 序带顶端**。
- 后台进程新建的非置顶窗口不会成为前台，因而被插入到该全屏窗口**之下**——即使调用 `SetWindowPos(HWND_TOP, SWP_NOACTIVATE)` 也难以稳定压过（实测 `overlay=8` / `competitor=7` 均被盖：[fullscreen-overlay-covered.png](./fullscreen-overlay-covered.png)、[acceptance-topmost-fullscreen.md](./acceptance-topmost-fullscreen.md) 的 `FAIL — off_default_tk`）。
- 结论：在“不置顶 + 不抢前台”前提下，**普通窗口层无法覆盖前台全屏**。这也解释了 `--start-fullscreen` 与 `--kiosk` 表现相同；正因如此，最终方案改为“把浏览器最小化并按住”，而不是试图覆盖它（见 §0.1）。

### 2.2 托盘气泡 8 秒零变化（ToastEnabled 0/1 都一样）

- Win10 起 `Shell_NotifyIcon(NIF_INFO)` 的托盘气泡被 Shell 重定向为 Toast，由 ShellExperienceHost 呈现。
- 触发全屏时，专注助手自动规则“**当我使用全屏应用时**”默认启用（“仅优先通知”），普通 Toast 被抑制，只会静默进入通知中心。
- 因此托盘气泡在窗口态与静态桌面、`ToastEnabled=0/1` 下都“逐帧零变化”（[notify2-0..8.png](./notify2-0.png)）。这说明抑制发生在**规则层**，不是全局开关层——也说明只改 ToastEnabled 无法救活任何气泡/Toast 通道。

### 2.3 FlashWindowEx 6 帧只有第 1 帧变

- `FlashWindowEx(FLASHW_ALL | FLASHW_TIMERNOFG)` 的可见目标是**任务栏按钮/标题栏**。
- 全屏时任务栏被 Shell 隐藏、标题栏不存在 → 无可见承载物；且目标（浏览器）本就处于前台，`TIMERNOFG` 语义下不再闪。
- 证据：[f11-flash-tb-0..5.png](./f11-flash-tb-0.png) 仅首帧有变化（Shell 一次重绘），不是“闪 5 次”。

> 三条通道的共同点：**都依赖“任务栏可见 / 普通窗口可压前台 / 通知不被规则抑制”中的至少一个前提**，而全屏恰好把三者全打破。所以后续候选必须换层：要么走 Shell 的**高优先级通知通道**，要么走**非窗口的感知通道**（音频/副屏），要么付出**高侵入或高权限**代价。

---

## 3. 候选手段总表（五维评估）

评分口径：

- **可行性**：在本机 + 本节约束下的实际可达性（高 / 中 / 低 / 不可行）。
- **侵入性**：是否打断用户操作或遮挡内容（无 / 轻 / 中 / 重）。
- **授权/签名**：无 / 需用户授权 / 需代码签名(+管理员)。
- **POC 成本**：S（≲100 行、无新依赖）/ M（需 WinRT 或原生互操作）/ L（需打包、签名、驱动级或未文档化 API）。
- **失败风险**：已知会翻车的点。

| # | 手段 | 可行性 | 侵入性 | 授权/签名 | POC 成本 | 关键失败风险 |
|---|------|--------|--------|-----------|----------|--------------|
| 1 | 系统 Toast + 自有 AUMID（普通） | 中（全屏下大概率被抑制） | 无 | 无 | M | 专注助手全屏规则抑制；无 AUMID 注册则静默丢弃 |
| 2 | Toast `urgent` 场景（19041+） | **中高（待实测）** | 无 | 无 | M | 版本/策略门控；用户可关闭；19045 第三方 Win32 支持存疑 |
| 3 | Toast `reminder` 场景（静音+按钮） | 中 | 无 | 无 | S–M | “仅闹钟”规则下仍可能被抑制；需至少一个按钮否则静默忽略 |
| 4 | 任务栏进度条 `SetProgressValue` | 不可行 | 无 | 无 | S | 全屏任务栏隐藏；托盘应用无任务栏按钮 |
| 5 | 任务栏缩略图工具栏按钮 `ThumbBarAddButtons` | 不可行 | 无 | 无 | M | 同上，且需窗口缩略图 |
| 6 | 任务栏覆盖图标 `SetOverlayIcon` | 不可行 | 无 | 无 | S | 同上 |
| 7 | `FlashWindowEx` | 已证不可行 | 无 | 无 | S | 任务栏/标题栏不可见 |
| 8 | 托盘气泡 `NIF_INFO` | 已证不可行 | 无 | 无 | S | 被专注助手抑制 |
| 9 | 改变 z 序（`HWND_TOP`，非 topmost） | 低 | 重（遮挡内容） | 无 | S | 后台窗口压不过前台全屏；需抢前台才可能生效 |
| 10 | 强制退出全屏（`PostMessage`/`SendInput` 发 F11） | 中（仅 F11 态） | 重（打断） | 无 | S | `--kiosk` 禁用 F11；合成键可能被忽略；用户被打断 |
| 11 | 抢前台 `SetForegroundWindow`（间接踢出全屏） | 中低 | 重 | 无 | M | 前台锁拒绝；改锁超时属“改系统设置”（禁止） |
| 12 | Windows 通知监听者 `UserNotificationListener` | 不可行（只读） | 无 | 需用户授权 + capability | S | 只能读/清除/移除通知，**不能发送** |
| 13 | UI Automation 通知事件（`UiaRaiseNotificationEvent`） | 不可行（非可视） | 无 | 无 | S | 面向屏幕阅读器，无横幅像素 |
| 14 | 音频提示（自播 `winsound`/`PlaySound`） | 高（全屏仍可播） | 轻 | 无 | S | 静音/音量为 0/设备切换/会议中；无法携带内容 |
| 15 | 副屏旁路（自有非置顶窗口放另一显示器） | 条件可行（需 ≥2 屏） | 轻–中 | 无 | S | 单屏无效；用户视线在全屏屏；DPI 适配 |
| 16 | `CreateWindowInBand` / `SetWindowBand(ZBID_UIACCESS)` | 高（可盖全屏） | 中 | **需签名 + 管理员安装** | L | 违反本轮约束；未文档化；安全软件拦截 |
| 17 | `WTSSendMessage` 系统消息框 | 低 | 重（模态阻塞） | 可能需服务/管理员 | M | 跨会话权限；模态打断；抢焦点 |
| 18 | Xbox Game Bar Widget 通知 | 不可行 | 无 | 无 | M | 明确返回 `SuppressedForFullScreenExclusive` |
| 19 | 通知中心留痕 + 退出后补发 | 可行但非即时 | 无 | 无 | S | 用户在全屏期间“无感”；只能事后感知 |

---

## 4. 逐项说明

### 4.1 系统 Toast + 自有 AUMID（#1 / #2 / #3）

**可行性**
- 桌面（非打包）应用可在 Win10 1709+ 通过 WinRT `ToastNotificationManager.CreateToastNotifier(AUMID)` 发 Toast；**前提是 AUMID 已注册**：
  - 路径 A（官方推荐）：开始菜单放一个带 `System.AppUserModel.ID` 属性的快捷方式，并在进程内 `SetCurrentProcessExplicitAppUserModelID(AUMID)`。
  - 路径 B（社区常用）：`HKCU\Software\Classes\AppUserModelId\<AUMID>` 写 `DisplayName`/`IconUri`（`windows-toasts` 的 `register_hkey_aumid` 即此路径）。是否需要快捷方式因系统版本而异，**必须先用可观测证据（`History.GetHistory`）确认投递成功**。
- 全屏下的可见性取决于专注助手；普通场景会被“使用全屏应用时”规则抑制。可用的“高优先档”是 `Scenario`：
  - `urgent`：官方 schema 描述为可突破专注助手/DND，`IsUrgentScenarioSupported()` 运行时自检（Windows 10 2004 / build 19041+）。**注意版本歧义**：另有“Important Notifications”文档标注需 Win11 Insider 22546+，与 `urgent` 不是同一特性，不要混用。
  - `reminder`：停留屏上直到用户处理，**至少需要一个按钮**，否则被静默忽略；可在 XML 里 `<audio silent="true"/>` 静音。
  - `alarm`：会循环警报音，与产品静默默认冲突，不推荐。
- 与 `ToastNotificationPriority.High` 的区别：High 只在“连接待机”时唤醒屏幕，**不等于能突破全屏抑制**，不要误用。

**侵入性**：无。Toast 是 Shell 的横幅，不抢焦点、不遮挡操作点。

**授权/签名**：无。桌面 AUMID 路径不需要管理员、不需要代码签名；HKCU 注册属于“应用自身注册”，不是系统设置（但仍应在验收中做前后快照，证明未触碰系统级键）。

**最小 POC 成本**：M。Python 侧可选 `windows-toasts`（自带 AUMID 注册脚本与 `Toast`/`ToastScenario` 封装）或 `winsdk`；需要处理 DPI 感知与通知未显示时的错误码。

**已知失败风险**
- 专注助手手动开启 / 规则被设为“仅闹钟” → 除 `alarm` 外全部不可见。
- 用户关闭该应用的通知开关 / 全局 Toast 关闭。
- 以**管理员提权**运行的进程发 Toast 可能不显示（已知限制）；`guard` 若提权需拆出非提权 helper。
- Toast 只在**主显示器**出现；全屏若在副屏需单独记录。
- `urgent` 的实际门控（地区/策略/用户开关/打包身份）尚不明确——**首要待验假设**。
- 无 AUMID 注册时投递“成功返回但永不显示”，容易误判。

### 4.2 任务栏三件套（#4 / #5 / #6）

`ITaskbarList3::SetProgressValue/SetProgressState`、`ThumbBarAddButtons`、`SetOverlayIcon` 的共同前提：**目标窗口有任务栏按钮且任务栏可见**。
- 全屏时 `MarkFullscreenWindow` 已让 Shell 隐藏任务栏 → 三者全部无承载物。
- `guard` 本身是托盘常驻、通常无可见主窗口 → 连任务栏按钮都没有，`SetProgressValue` 直接无效。
- 次级风险：`ITaskbarList3` 需在 STA 线程、需有效 HWND；跨进程给 Chrome 设进度既不合规也无意义。

**结论：结构性不可行**，不是“再调调参”能救的。

### 4.3 FlashWindowEx / 托盘气泡（#7 / #8）

已被本机证据否定（§2.2、§2.3）。保留在清单里只为避免后续重复试错。若将来任务栏恢复可见（退出全屏），二者可作为**退出全屏后的补充提醒**，但不能作为全屏期间的主通道。

### 4.4 改变 z 序（#9）

- 理论上 Chrome 全屏不是 topmost，`SetWindowPos(HWND_TOP, SWP_NOACTIVATE)` 有机会插入其上方；但实测（§2.1）后台窗口会被前台全屏压住。
- 要让 z 序生效通常得先成为前台（`SetForegroundWindow`），这已滑向“抢焦点/踢出全屏”，且会遮挡用户正在看的内容。
- 即使成功，也等于在用户屏幕上盖一块不属于 Shell 的矩形：**侵入性重、体验差、易被判定为“变相置顶”**。
- 结论：技术可行性与合规性都差，**不推荐**。

### 4.5 强制退出全屏（#10 / #11）

- `PostMessage(hwnd, WM_KEYDOWN, VK_F11, ...)` / `SendInput` 发 F11：对 `F11` 全屏有效；`--start-fullscreen` 亦吃 F11；**`--kiosk` 禁用 F11**（证据：[f11-kiosk/](./f11-kiosk)），只能 `Alt+F4`/`WM_CLOSE`，那会直接关掉浏览器，不可接受。
- Chromium 对合成键盘消息的处理并不保证与真实按键一致（部分版本会校验输入来源），存在“发了没反应”的风险。
- 即使成功：用户的全屏被强行打断、画面闪回窗口态，属于**重侵入**，与“专注守护”产品的温和定位冲突。
- `SetForegroundWindow` 路径受前台锁限制；通过 `SPI_SETFOREGROUNDLOCKTIMEOUT` 绕过属于**改系统设置（明确禁止）**；`AttachThreadInput` 属脆弱 hack。
- 结论：仅可作为“用户明确同意的高打断等级”可选项，**不作为推荐主通道**。

### 4.6 Windows 通知监听者（#12）

`UserNotificationListener` 只能：读取通知、清除通知、移除单条通知；需要 `userNotificationListener` capability 与 `RequestAccessAsync` 用户授权。
- **不能发送通知**，因此不能作为提醒通道。
- 但它是**验收工具**：可在测试中枚举通知中心条目，作为“Toast 确实投递”的旁证（与 `History.GetHistory(AUMID)` 互为校验）。

### 4.7 UI Automation 事件（#13）

`UiaRaiseNotificationEvent` / `UIA_SystemAlertEvent` 是**给辅助技术（屏幕阅读器）**的事件，不是可视提醒；不会在屏幕上产生横幅像素。
- 对“可感知”目标无效（除非用户就是屏幕阅读器用户，那是另一条产品线）。
- 可作为无障碍增强，但不能计入全屏提醒的可行性。

### 4.8 音频提示（#14）

- 全屏窗口不劫持音频会话，第三方进程自播声音（`winsound.PlaySound` / `sounddevice`）在 `F11`/`--start-fullscreen`/`--kiosk` 下均可听见，**无需任何权限、零窗口、零侵入**。
- 限制：无法携带内容（只能表达“该休息了”这类固定语义）；受系统音量、静音、输出设备切换、会议/通话影响；本机通知音已关，必须**自播**而不是依赖 Toast 音。
- 定位：**辅助/兜底通道**，可与 Toast 并行，用于“Toast 被抑制时至少还有一声”。

### 4.9 副屏旁路（#15）

- 若机器 ≥2 显示器且全屏在 A 屏，把自有**非置顶**窗口放到 B 屏，是完全合规且可见的——它不在全屏窗口的覆盖范围内，也不受专注助手影响（专注助手只抑制通知，不隐藏窗口）。
- 限制：单屏无效；用户注意力仍在 A 屏，可能“看不见”；多屏 DPI 不同需适配；窗口仍不得置顶。
- 定位：多屏环境的低成本增强，不能作为唯一方案。

### 4.10 `CreateWindowInBand` / `SetWindowBand` + UIAccess（#16）

- `ZBID_UIACCESS` 窗口带位于普通窗口带之上，**可以盖住全屏**，是“技术上最强”的方案。
- 代价：需要 `uiAccess="true"` 清单 + **代码签名** + 安装到受信任路径（Program Files/System32）+ 管理员安装；`CreateWindowInBand` 属未文档化 API，安全软件与反作弊会拦截。
- 与“无需签名、不改系统设置、纯调研”的约束直接冲突；且它本质就是“置顶替代品”，体验侵入性中等（遮挡内容）。
- 结论：列为**高成本备选**，不推荐。

### 4.11 `WTSSendMessage`（#17）

- 在指定会话弹出系统消息框，跨会话/服务上下文需要额外权限；从普通用户进程调用大概率 `ACCESS_DENIED` 或行为不确定。
- 模态、抢焦点、必须用户点击才能消失——**重侵入**，且是否显示在全屏之上无保证。
- 结论：不可取。

### 4.12 Xbox Game Bar Widget（#18）

官方对 Widget 通知的返回结果明确包含 `SuppressedForFullScreenExclusive` / `SuppressedForQuietHours`——与我们的场景正好撞在抑制条件上。**不可行**。

### 4.13 通知中心留痕 + 退出后补发（#19）

- 被专注助手抑制的 Toast 仍会进入通知中心；用户退出全屏后能看到。
- 缺点：全屏期间“无感”，不满足“可感知”的实时要求；但作为**兜底与审计**很有价值（证明系统收到了提醒）。
- 建议与主通道组合：全屏期间走 `urgent`，若仍被抑制则至少保证留痕，退出全屏补发一次普通 Toast。

---

## 5. 推荐方案与边界

### 5.1 推荐：Shell Toast + 自有 AUMID + 分档升级

```
非全屏            → Toast(scenario=default, audio=silent)
全屏 & urgent 可用 → Toast(scenario=urgent,  audio=silent)
全屏 & urgent 不可用 → Toast(scenario=reminder, audio=silent, 至少1个按钮)
全部被抑制         → 通知中心留痕 + 退出全屏补发 + 可选自播音频
```

### 5.2 为什么选它

1. **层级正确**：它绕开了“任务栏/z 序/前台焦点”这三个在全屏下必然失效的依赖，直接走 Shell 通知管线。
2. **三种全屏形态一致**：`F11`、`--start-fullscreen`、`--kiosk` 对 Toast 没有区别（不像 F11 强退方案在 kiosk 下失效）。
3. **合规**：Toast 是系统组件绘制的，不是我们的窗口；我们不置顶、不抢焦点、不改设置、不签名的路径成立。
4. **可观测**：`History.GetHistory(AUMID)` + UIA + 屏幕帧差三重证据，验收可自动化。
5. **可降级**：`urgent → reminder → 留痕/音频` 形成确定性兜底，不会“全有或全无”。

### 5.3 方案边界（必须写进产品说明）

- 依赖**用户/系统策略**：专注助手手动开启、每应用通知关闭、全局通知关闭时，任何 Toast 都会失效——这是系统赋予用户的权利，第三方不应绕过。
- `urgent` 不是“永久免打扰豁免”，用户可在设置中限制。
- 只保证**主显示器**可见。
- 提权进程可能无法发通知。

---

## 6. 验证方案（不置顶真实窗口、不改系统设置）

> 目的：证明“推荐通道在全屏下确实可感知”，同时用机器可检的方式证明**没有**违反两条禁令。以下为设计，不是实施记录。

### 6.1 前置记录（只读，只记录不改）

| 项 | 采集方式 |
|----|----------|
| 显示器拓扑/主屏/DPI | `EnumDisplayMonitors` + `GetDpiForMonitor` |
| 专注助手状态与自动规则 | 注册表快照（见 6.4），只记录 |
| 通知总开关 / 每应用开关 | `HKCU\...\Notifications\Settings` 快照 |
| `SHQueryUserNotificationState` | 每次试验前后各采一次，期望全屏期 `QUNS_BUSY` |
| `IsUrgentScenarioSupported()` | 启动自检并写入日志 |
| 浏览器进程/版本/启动参数 | 命令行走读 |

### 6.2 试验矩阵（每格 10 次，间隔 ≥30s）

| 组 | 条件 | 期望 |
|----|------|------|
| A 控制 | 浏览器窗口态 + 普通 Toast | 可见（证明发送链路与检测链路正常） |
| B 复现 | `F11` 全屏 + 普通 Toast | 不可见（复现 §2.2 抑制） |
| C 关键 | `F11` 全屏 + `urgent` | 可见 ≥9/10 |
| D 关键 | `--start-fullscreen` + `urgent` | 可见 ≥9/10 |
| E 补充 | `--kiosk` + `urgent` | 可见 ≥9/10 |
| F 降级 | `F11` + `reminder`（静音+按钮） | 停留屏上；记录是否可见 |
| G 兜底 | `F11` + 自播音频 | 可听见 ≥9/10（不依赖通知音） |
| H 多屏 | 全屏在副屏 + 主屏 Toast | 可见；反向再测一次 |

### 6.3 观测指标（每个试验统一采集）

1. **可见性（像素级）**：按 DPI 换算的主屏右下角通知区域裁剪，10 fps 抓帧 10s；与基线帧做差，计算变化像素比例；出现持续 ≥1 帧的横幅区域变化记为“可见”，并记录**出现延迟**。
2. **投递性（管线级）**：`ToastNotificationManager.History.GetHistory(AUMID)` 是否新增条目；`UserNotificationListener` 交叉校验（需用户授权，仅测试环境）。
3. **文本性（UIA）**：枚举 ShellExperienceHost 的 `Windows.UI.Core.CoreWindow`，读取通知横幅的 `Name`，确认内容匹配（证明不是别的系统提示）。
4. **不抢焦点**：以 20 Hz 采样 `GetForegroundWindow()` 与 `GetGUIThreadInfo`，全程必须等于浏览器 HWND；任一次偏离即失败。
5. **未置顶**：`EnumWindows` + `GetWindowLongPtr(GWL_EXSTYLE)`，断言：
   - 本进程无任何可见顶层窗口；
   - 全屏期间不存在带 `WS_EX_TOPMOST` 的新窗口；
   - 浏览器 HWND 的 z 序位置未被人为改变。
6. **未改设置**：试验前后导出并比较以下键的完整内容（哈希对比）：
   - `HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings`（递归）
   - 专注助手相关键（`...\CloudStore\...quiethourssettings`，二进制导出比对）
   - `HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\Advanced`（仅比对可能被误改的通知相关项）
   - 以及 `SPI_GETFOREGROUNDLOCKTIMEOUT` 的值（只读，断言未变）
7. **系统状态旁证**：`SHQueryUserNotificationState` 在全屏期应为 `QUNS_BUSY`（D3D 独占则为 `QUNS_RUNNING_D3D_FULL_SCREEN`），并与像素证据一致。

### 6.4 通过标准（建议）

- C/D/E 每组 ≥9/10 在 **3s 内**出现横幅像素变化，且 UIA 文本匹配、`History` 有条目；
- 焦点采样全程零偏离；
- topmost 断言全部通过；
- 注册表前后哈希完全一致；
- 若 C/D/E 任一不达标 → 记录为 `urgent` 不可用，产品侧降级为 `reminder`/音频/留痕组合，并在文档中标注版本限制。

### 6.5 失败即结论（必须记录，不许“调参糊过去”）

- `IsUrgentScenarioSupported()` 为 false → `urgent` 在本机不可用，直接走降级档；
- Toast 投递返回成功但像素/UIA 均无变化 → 判定“被抑制”，不许用“可能显示了”模糊结论；
- 出现焦点变化或 topmost 窗口 → 该格判 **违反约束**，作废重测。

### 6.6 关于“不置顶真实窗口”的结构性证明

Toast 由 Shell 绘制，`guard` 侧只调用通知 API、不创建任何可见窗口；因此“不置顶”不是靠自觉，而是**结构上无窗口可置顶**。验收只需断言“本进程无可见顶层窗口 + 无 topmost”即可闭环。

---

## 7. 风险与未知项（按优先级）

| 级别 | 项 | 说明 | 处置 |
|------|----|------|------|
| P0 | `urgent` 在 19045 第三方 Win32 的可用性 | 文档存在版本/门控歧义；本机未实测 | 首项验证；失败即降级 |
| P0 | 无 AUMID 注册 → 静默丢弃 | 返回成功但不显示，最易误判 | POC 第 0 步用 `History` 自证 |
| P1 | 专注助手被用户手动开启/设为“仅闹钟” | 任何 Toast 都不可见 | 明确告知，不绕过 |
| P1 | 提权进程无法发通知 | `guard` 若以管理员运行会踩坑 | 非提权主进程 + helper |
| P1 | 仅主显示器显示 | 多屏场景用户可能在副屏 | 记录拓扑；副屏旁路补充 |
| P2 | 通知横幅时长有限（默认约 5s） | 用户可能错过 | `reminder`/`urgent` 停留更久 |
| P2 | 音频兜底受静音/设备影响 | 本机通知音已关 | 自播音频、可选开关 |
| P2 | `--kiosk` 无法 F11 退出 | 强退类方案在 kiosk 下失效 | 不依赖强退 |
| P3 | DPI/缩放导致截图区域错位 | 影响验收而非功能 | 按 `GetDpiForMonitor` 换算 |
| P3 | `QUNS_BUSY` 也包含“演示模式” | 全屏检测可能误判 | 叠加“前台窗口覆盖整屏 + 任务栏不可见” |

---

## 8. 参考资料

官方文档
- Toast 内容 schema（`scenario` 语义：default/reminder/alarm/incomingCall/urgent；`audio silent`；reminder 需按钮）：<https://learn.microsoft.com/en-us/uwp/schemas/tiles/toastschema/element-toast>
- 桌面应用发本地 Toast 与 AUMID 注册：<https://learn.microsoft.com/en-us/windows/apps/design/shell/tiles-and-notifications/send-local-toast>
- `SetCurrentProcessExplicitAppUserModelID`：<https://learn.microsoft.com/en-us/windows/win32/api/shobjidl_core/nf-shobjidl_core-setcurrentprocessexplicitappusermodelid>
- `ToastScenario` 枚举：<https://learn.microsoft.com/en-us/uwp/api/windows.ui.notifications.toastscenario>
- `IsUrgentScenarioSupported`：<https://learn.microsoft.com/en-us/uwp/api/windows.ui.notifications.toastnotificationmanager.isurgentscenariosupported>
- `SHQueryUserNotificationState` / `QUERY_USER_NOTIFICATION_STATE`：<https://learn.microsoft.com/en-us/windows/win32/api/shellapi/nf-shellapi-shqueryusernotificationstate> · <https://learn.microsoft.com/en-us/windows/win32/api/shellapi/ne-shellapi-query_user_notification_state>
- 通知与“勿扰/专注助手”：<https://learn.microsoft.com/en-us/windows/apps/design/shell/tiles-and-notifications/notifications-and-do-not-disturb-in-windows>
- `ITaskbarList3`（进度条/缩略图工具栏/覆盖图标）：<https://learn.microsoft.com/en-us/windows/win32/api/shobjidl_core/nn-shobjidl_core-itaskbarlist3> · `SetProgressValue` <https://learn.microsoft.com/en-us/windows/win32/api/shobjidl_core/nf-shobjidl_core-itaskbarlist3-setprogressvalue> · `ThumbBarAddButtons` <https://learn.microsoft.com/en-us/windows/win32/api/shobjidl_core/nf-shobjidl_core-itaskbarlist3-thumbbaraddbuttons>
- `ITaskbarList2::MarkFullscreenWindow`：<https://learn.microsoft.com/en-us/windows/win32/api/shobjidl_core/nf-shobjidl_core-itaskbarlist2-markfullscreenwindow>
- `FlashWindowEx`：<https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-flashwindowex>
- `UserNotificationListener`：<https://learn.microsoft.com/en-us/uwp/api/windows.ui.notifications.management.usernotificationlistener>
- `UiaRaiseNotificationEvent`：<https://learn.microsoft.com/en-us/windows/win32/api/uiautomationcoreapi/nf-uiautomationcoreapi-uiaraisenotificationevent>
- `WTSSendMessage`：<https://learn.microsoft.com/en-us/windows/win32/api/wtsapi32/nf-wtsapi32-wtssendmessagea>
- `SetForegroundWindow` 与前台激活限制：<https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setforegroundwindow>

源码与实现
- Chromium 全屏处理（`SWP_NOZORDER` + `MarkFullscreenWindow`）：<https://source.chromium.org/chromium/chromium/src/+/main:ui/views/win/fullscreen_handler.cc>

社区/工具
- `windows-toasts`（Python，含 AUMID 注册脚本与场景封装）：<https://pypi.org/project/windows-toasts/> · 文档 <https://windows-toasts.readthedocs.io/en/latest/>
- `toasted`：<https://pypi.org/project/toasted/>
- `winsdk`：<https://pypi.org/project/winsdk/>

本仓库证据
- 全屏弹层被盖：[fullscreen-overlay-covered.png](./fullscreen-overlay-covered.png)、[fullscreen-overlay.png](./fullscreen-overlay.png)
- Flash 逐帧：[f11-flash-tb-0.png](./f11-flash-tb-0.png) ~ [f11-flash-tb-5.png](./f11-flash-tb-5.png)、[f11-flash-top-0.png](./f11-flash-top-0.png) ~ [f11-flash-top-5.png](./f11-flash-top-5.png)
- 托盘气泡逐帧：[notify2-0.png](./notify2-0.png) ~ [notify2-8.png](./notify2-8.png)、[notify-base-br.png](./notify-base-br.png)
- kiosk 行为：[f11-kiosk/](./f11-kiosk)
- 方案 A 验收失败记录：[acceptance-topmost-fullscreen.md](./acceptance-topmost-fullscreen.md) / [.json](./acceptance-topmost-fullscreen.json)（已废弃：置顶功能已整体移除，仅作历史存档）
