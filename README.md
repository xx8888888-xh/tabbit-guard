# Tabbit Guard · 观看守门员

一个 Windows 本地小工具：**只要 Tabbit 浏览器开着（有可见窗口），就开始计时；每 20 分钟全屏打断一次，提醒你去学习/工作。**
纯本地、不联网，常驻内存约 47 MB，空转 CPU ≈ 0.1%。

> **注意**：交付口径与当前代码行为以 [DELIVERY.md](DELIVERY.md) 为准。
> 本文部分内容已落后于代码（固定 20 分钟周期、最小化计时、Run 命令参数、体积/字节数），
> 逐条差异见 `DELIVERY.md` 第 4 节。

---

## 1. 一条命令启动

```powershell
.\run_guard.bat
```

等价命令：

```powershell
.\.venv\Scripts\python.exe run.py
```

第一次在新机器上部署：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run_guard.bat
```

> 本机已存在 `.venv`（Python 3.11），上面两步不用重跑。
> `run_guard.bat` 用 `pythonw.exe` 启动，**不会留一个黑色控制台窗口**；要看实时输出/排错就用 `.\run_console.bat`（同样的参数，带控制台）。
> 两个 .bat 都必须是 **CRLF 行尾**（LF-only 的批处理会被 cmd 解析错，表现为“双击没反应”）。

启动时会打印一行自检（同时写入 `%APPDATA%\TabbitGuard\logs\guard.log`）：

```
[startup] WebView2 Runtime: 150.0.4078.83；overlay_backend=web
```

没有 WebView2 时会打印 `未检测到（将自动使用 tkinter 兜底）`，功能不受影响。

也可以直接双击 **`TabbitGuard.exe`**（58 KB 的原生启动器，内嵌 `assets/icons/app-icon.ico`，默认走 `--launch-browser`，即先出密码窗、验证通过再拉起浏览器）。它只是把正确的 venv Python 拉起来，逻辑与 `run.py --launch-browser` 完全一致；exe 上看到的就是应用图标。自启/只驻留托盘请显式加 `--hidden`。

图标策略：

- **托盘**：按注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize\SystemUsesLightTheme` 自动选——浅色任务栏用 `tray-on-light-*`（深色 glyph），深色任务栏用 `tray-on-dark-*`（白色 glyph）；程序运行中每 20 秒复查一次，切换系统主题无需重启。
- **窗口 / exe**：`app-icon.ico`（16/24/32/48/64/128/256 七档内嵌），同时设置 `AppUserModelID`，任务栏与 Alt+Tab 都显示正确图标。

### 1.1 直接分发（双击就跑，不需要 Python）

`%LOCALAPPDATA%\Programs\TabbitGuard\` 是**固定安装目录**（当前用户级，不需要管理员），
**整个文件夹拷给对方就能用**，不需要装 Python、不用建 venv。

> 位置刻意不放在源码仓库或临时工作目录里：那些目录可能被清理/改名，而开机自启项与桌面快捷方式
> 指向的是绝对路径，目标一消失就会静默失效。安装目录跟着用户账户走，删仓库不影响它。

| 文件 | 作用 |
|---|---|
| `TabbitGuard.exe` | 主程序（PyInstaller onedir，无控制台；双击 = `--launch-browser`，先出密码窗） |
| `run_guard.bat` | 双击入口（等同双击 exe，先验密码再拉起浏览器） |
| `assets\guard-screen.html` + `guard-screen.manifest.json` | 新界面（自检会核对体积/版本/哈希清单） |
| `assets\icons\app-icon.ico`、`assets\fonts\…` | 图标与字体 |
| `使用说明.txt` | 3 分钟上手 |
| `_internal\` | 运行时依赖（Python/PyWebView/pythonnet 等，不含源码、测试、venv） |

重新打包（**直接写进安装目录**；守门员在跑时会先拦下来，避免删一半留下坏目录）：

```powershell
.\.venv\Scripts\python.exe tools\build_dist.py            # 构建 + 目录结构检查 + 用安装目录里的 exe 自检/离屏渲染
.\.venv\Scripts\python.exe tools\build_dist.py --no-selftest
```

本机实测：目录 55.21 MB（1030 个文件），exe 7.1 MB；`dist-selfcheck.txt` 记录冻结程序四项自检 4/4、离屏渲染 863 KB PNG。
目录里不含 `tests` / `tools` / `.venv` / `requirements.txt` / 源码 `.py`（构建脚本会自动断言）。

---

## 2. 判定规则（实测，不是猜的）

### 2.1 实测到的 Tabbit 特征

| 项目 | 实测值 | 获取方式 |
|---|---|---|
| 可执行文件名 | `Tabbit Browser.exe` | 枚举进程 + `QueryFullProcessImageNameW` |
| 匹配用进程名 | `tabbit browser`（去扩展名、小写） | `process_names` 默认值 |
| 主窗口类名 | `Chrome_WidgetWin_1` | `GetClassName` |
| 窗口标题样本（开 TEDx 时） | `TEDx Talks - YouTube - Tabbit` | `GetWindowTextW` |
| 窗口标题样本（普通页） | `新标签页 - Tabbit` | 同上 |
| 内核 | Chromium 1.20.21.0（Chromium 分支） | 进程版本信息 |
| 关掉所有窗口后 | 主进程 + 12 个子进程仍常驻，**可见窗口 0 个** | 实测，关窗 1 小时后仍在 |

结论：**进程存在 ≠ 正在看**。所以判定采用「**可见窗口为主、进程为辅**」：

```
detected  = 存在属于 Tabbit 主进程组的「可见」顶层窗口，且窗口类命中 Chrome_WidgetWin_1
            （类名未命中时退回「任意可见顶层窗口」，兜底 Tabbit 升级换类名）
counts    = detected 且 (窗口未最小化 或 count_when_minimized=True)
instances = 主进程数（父进程不属于同名进程组），用于多开去重
```

- 进程枚举只做**预筛**（Toolhelp32 快照，约 1–3 ms），排除 `--type=renderer` 等子进程；
- 多开/多窗口只算**一份**时间，不会叠加；
- 标题、TEDx、标签页**完全不参与判定**——按需求更正，只要 Tabbit 在就计时。

### 2.2 边界规则（`tests/test_detect.py` 逐条覆盖）

| 场景 | 行为 | 测试 |
|---|---|---|
| 浏览器启动（可见窗口出现） | 立刻进入计时，`session_start` 落盘 | `test_window_appears_starts` |
| 关掉所有窗口但进程常驻 | **判定已关闭**，立即停止计时并结算 | `test_process_without_window_is_closed` |
| 最小化 | 默认继续计时（`count_when_minimized=true`），可关掉 | `test_minimized_configurable` |
| 被其他窗口遮挡 | 继续计时（只看窗口是否可见，不看前台焦点） | `test_visible_behind_other_window` |
| 彻底退出 → 再打开 | 间隔 ≤ `absent_end_sec`(90s) 内视为同一会话，不重复起算；超过则结算后重开 | `test_crash_restart_same_session` |
| 崩溃后重启 | 同上：90 秒内重启不重复起算、不重复打断 | 同上 |
| 开机时浏览器已在跑 | 首轮轮询（≤0.5 s）就抓到 | `test_guard_started_after_browser_already_running` |
| 同时开多个 Tabbit 实例/多窗口 | `instances=2` 仍只计一份，`window_count` 只作展示 | `test_instances_dedup_two_browsers` |
| 别的进程有个同名/相似窗口 | 忽略（按 pid 过滤） | `test_window_of_unrelated_process_ignored` |

**20 分钟从「浏览器出现」或「上一次打断结束（延长/去学习）」重新起算**，由 `GuardMachine` 状态机负责：

```
idle --可见窗口--> counting --到 20 min--> interrupt --延长 1~5 min--> extend --到期--> interrupt
                     ^                        |                              |
                     +---- 窗口消失 → absent / session_end（结算）            +-- 去学习 → counting
```

### 2.3 判定探针

```powershell
.\.venv\Scripts\python.exe run.py --probe
```

每秒一行，实时打印：是否检测到 Tabbit / 计时开关 / 窗口数 / pid / 本次已累计 / 距下次打断 / 今日汇总。
可直接肉眼复核“到底认没认出来”。

---

## 3. 功能与用法

| 功能 | 说明 |
|---|---|
| 自动计时 | 检测到 Tabbit 可见窗口即开始，无需手动 |
| 20 分钟打断 | 无边框全屏层覆盖虚拟桌面，但**不置顶、不抢焦点**；同时把浏览器最小化，并在整个提醒/锁定期间持续按回去（只最小化，绝不关进程/关窗口）；间隔可配 15/20/25/30，改配置即时生效 |
| 5 分钟应急 | 打断界面默认展示「再看 5 分钟」缓冲说明 |
| 延长 1–5 分钟 | 打断界面上 1/2/3/4/5 分钟按钮，也可按键盘 `1`–`5`；`Esc` 等同关闭 |
| 关闭程序 | 任何时候点「关闭程序」→ 只打开三问界面；**答完「真的关掉」才退出**；Esc/数字键 1–5 在三问里被页面屏蔽，Alt+F4 / window.close 由宿主窗口拦截（拦截事件记 `close_blocked`） |
| 三个问题 | ①我是否已经完成今天的所有任务？②我是否已经为今天做了足够有价值的事？③我现在的心情是否需要观看视频？ |
| 劝阻分支 | 答案不是「是、是、否」→ 页面给「再给我 5 分钟」→ 照常按延长 5 分钟处理，日志 `kind=persuaded` |
| 日汇总 | 托盘菜单「今日汇总（今天看了多久）」打开独立窗口：今天观看总时长、被打断次数、三问答案分布、最近一次延长记录；控制面板显示同样的三项汇总，退出时把当天汇总写入日志。数据只读 `%APPDATA%\TabbitGuard\quiz\*.jsonl`，不另存一份 |
| 自定义背景 | 托盘「选择背景图片…」或面板「选择本地图片」→ 复制进数据目录、写配置并立刻套用；「恢复默认」清除 |
| 可爱风文字 | 站酷快乐体 ZCOOL KuaiLe（OFL-1.1，随包内联进 HTML） |

### 3.1 改背景

- 托盘右键 →「选择背景图片…」→ 系统文件对话框（png/jpg/webp/bmp，建议 ≥1920×1080）；
- 或控制面板 →「打断画面背景」→ **选择本地图片**；两条入口走同一套逻辑；
- 选中后图片会被复制到 `%APPDATA%\TabbitGuard\background.<后缀>`，绝对路径写进 `config.json` 的 `background_image`，并立即通过 `GuardScreen.setBackground("D:\...\background.jpg")` 套到当前/下一次打断；
- **恢复默认** → 回到奶油渐变插画；旁边的滑杆调「背景暗化/模糊强度 0–12」（默认 6），保存进配置；
- 图片被移动/删除时自动回落默认主题，只在面板上提示，不弹错误框；
- 也可直接改 `%APPDATA%\TabbitGuard\config.json` 的 `background_image`（绝对路径，留空为默认）。

### 3.2 改时长（15/20/25/30，改完不重启也生效）

控制面板「节奏设置」：打断间隔（默认 20 分钟）、应急缓冲（默认 5 分钟）、最小化是否继续计时、检测进程名。
或编辑 `%APPDATA%\TabbitGuard\config.json`（把 `interval_min` 改成 **15 / 20 / 25 / 30** 之一，其它值会自动夹到 1–120 分钟区间）：

```json
{
  "interval_min": 25.0,
  "grace_min": 5.0,
  "extend_options": [1, 2, 3, 4, 5],
  "count_when_minimized": true,
  "absent_end_sec": 90,
  "process_names": ["tabbit browser", "tabbit"],
  "window_classes": ["Chrome_WidgetWin_1"],
  "require_window": true,
  "overlay_backend": "web"
}
```

**热更新**：程序每 2 秒按 SHA256 内容指纹复查配置文件，改动即生效、**不用重启**；
`next_interrupt_in()` 每次都用 `interval_sec - watched` 现算，所以下一轮剩余时间立刻按新值重算（并记一条 `config_reload` 事件，含 `previous_interval_min` 与重算后的 `next_interrupt_in`，托盘同时弹气泡）。

| 键 | 默认 | 含义 |
|---|---|---|
| `interval_min` | `20.0` | 每多少分钟打断一次（常用 15/20/25/30，热更新） |
| `grace_min` | `5.0` | 每次打断的应急缓冲（界面展示 + “再看这么久”按钮） |
| `extend_options` | `[1,2,3,4,5]` | 可延长分钟数（同时决定页面上的按钮） |
| `count_when_minimized` | `true` | 最小化/被遮挡是否继续计时 |
| `absent_end_sec` | `90` | 窗口消失多久算“本次使用结束”（容忍崩溃重启） |
| `process_names` | `["tabbit browser","tabbit"]` | 进程名预筛 |
| `window_classes` | `["Chrome_WidgetWin_1"]` | 主窗口类名 |
| `require_window` | `true` | 必须有可见窗口才算“在用” |
| `background_image` | `""` | 自定义背景绝对路径，空=默认 |
| `background_blur` | `6.0` | 背景暗化/模糊强度，0–12（0=原图） |
| `overlay_backend` | `"web"` | `web`=WebView2 + HTML；`tk`=Pillow + tkinter 兜底 |
| `prewarm` | `false` | 打断前 45 秒预热 WebView2（到点几乎立刻显示，但临时多吃 ~100 MB；预热在后台线程做，不卡界面） |
| `time_scale` | `1.0` | 时间缩放，验收用（0.015 把 20 分钟压成 18 秒） |
| `overlay_monitor` | `"all"` | 覆盖层铺在哪块屏：`all`=虚拟桌面（多屏一起铺，默认）/ `primary`=只铺主屏 / `active`=只铺鼠标所在那块屏（多屏混合 DPI 推荐） |

### 3.3 开机自启（用户级，不需要管理员）

自启用 **当前用户的 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`**，值名 `TabbitGuard`，
登录即执行 `"<TabbitGuard.exe>" --hidden`（只驻留托盘，不弹密码窗、不抢浏览器）。
选注册表而不是“启动文件夹快捷方式”的理由：纯文本命令、路径变了改一行即可、不依赖 .lnk 解析，
作用域天然是当前用户——**不碰 HKLM、不触发 UAC**。

```powershell
& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --install-autostart     # 安装（用户级）
& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --uninstall-autostart   # 移除
```

源码环境用 `.\.venv\Scripts\python.exe run.py --install-autostart`（写入的是 pythonw + run.py --hidden）。
安装时会顺手清掉旧版本留下的 `启动\Tabbit Guard.lnk`，避免登录时起两份。

### 3.4 桌面快捷方式指向包装层

```powershell
& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --install-shortcut
```

它会把**桌面 / 公共桌面 / 开始菜单**里所有指向 `Tabbit Browser.exe` 的 `.lnk` 改成指向包装层
+ `--launch-browser`（没有就新建桌面 `Tabbit Browser.lnk`）；双击后先出密码窗，通过后才拉起浏览器。
改写后会回读校验：公共桌面这类当前用户没有写权限的链接会输出 `SKIP …（需手动删除）`，
不会假装成功。

### 3.5 设置密码（只读 stdin，不接受 argv/env）

**由用户本人执行一次**，命令里不要带密码：

```powershell
& "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --set-password
# 或源码： .\.venv\Scripts\python.exe run.py --set-password
```

终端下无回显、要输两遍确认；管道输入只读一行。写入 `%LOCALAPPDATA%\TabbitGuard\gate.dat`
（PBKDF2-HMAC-SHA256 210000 次 + 当前用户 DPAPI + ACL 仅当前用户），输出只有
“已写入/ACL 生效/回读校验通过”，**不打印、不落盘任何明文**。

### 3.6 其它命令

```powershell
run.py --panel                 # 已运行则叫出控制面板
run.py --hidden                # 只驻留托盘（开机自启用这个）
run.py --launch-browser        # 先出密码窗，验证通过才拉起浏览器（无参数时默认）
run.py --degrade               # 等同按住 Shift：仅密码校验，直接拉起浏览器、不启动守门员
run.py --preview out.png       # 离屏渲染打断界面
run.py --preview-quit out.png  # 离屏渲染三问界面
run.py --selfcheck             # 只跑首次运行自检并输出 JSON（0=通过 / 2=有缺项）
run.py --reset-today           # 只清空今天记录
run.py --reset-data            # 清空全部本地记录（谨慎）
```

### 3.5 数据落盘

`%APPDATA%\TabbitGuard\`

| 文件 | 内容 |
|---|---|
| `config.json` | 配置 |
| `state.json` | 运行状态快照（重启后恢复会话，避免重复起算） |
| `events.jsonl` | 全部事件（每行一条 JSON，含 `date` 字段）：`session_start` / `watch` / `interrupt` / `extend` / `study` / `answer` / `close_blocked` / `quit_request` / `quit` / `system_pause` / `system_resume` / `config_reload` / `power_listener` / `startup` / `tick_lag`（主线程单次卡顿 ≥1.5s）/ `selfcheck`（首次运行自检四项）/ `overlay_discarded`（迟到界面被丢弃）/ `overlay_action_dropped`（同批重复动作）/ `overlay_lost` / `overlay_failed` / `gate_aborted` / `focus_restore` |
| `quiz\YYYY-MM-DD.jsonl` | **当天唯一凭据（日汇总只读它）**：三问答案 + 打断 + 延长三类记录混在同一个按天 JSONL 里，靠 `record` 字段区分 |
| `logs\guard.log` | 滚动日志（1 MB × 3） |

`quiz\YYYY-MM-DD.jsonl` 的三种记录（每行一条）：

```json
{"record":"quiz","ts":"2026-11-06T21:03:12+08:00","date":"2026-11-06",
 "q1":true,"q2":true,"q3":false,"verdict":"good","source":"web",
 "watched_seconds":1215.3,"today_watched_seconds":3600.0,"today_interrupt_index":2}
{"record":"interrupt","ts":"2026-11-06T21:03:12+08:00","date":"2026-11-06",
 "index":2,"today_watched_seconds":3600.0,"session_seconds":1215.3}
{"record":"extend","ts":"2026-11-06T21:08:15+08:00","date":"2026-11-06",
 "minutes":5,"extend_kind":"persuaded","today_watched_seconds":3900.0}
```

- `interrupt`：每次全屏打断 +1，`index` 即“今天第几次被打断”；
- `extend`：每次延长（含劝阻分支 `extend_kind=persuaded`），`minutes` 是延长了多少分钟；
- `quiz`：三问答案，`verdict=good` 表示「是、是、否」；
- 日汇总（`guard/dayview.py`）从这三类记录里算「今天观看总时长 / 被打断次数 / 三问答案分布 / 最近一次延长」，**不另建存储**；没有 `record` 字段的旧行按字段特征兼容识别。

读取端会跳过被强杀写坏/截断的行，不会让下次启动崩掉（`tests/test_store.py` 覆盖）。

> 文案差异：HTML 三问层为了可爱风，把题目写成「今天所有任务都完成了吗？」「今天有做够有价值的事吗？」「现在真的需要看视频吗？」——语义与原三问一一对应（q1/q2/q3），落盘字段不变；tkinter 兜底界面用原句。

### 3.6 首次运行自检（不弹窗、不装东西）

每次启动都会跑四项检查，结果写入 `events.jsonl`（`type=selfcheck`）和 `logs\guard.log`，
并在**托盘菜单第一行**显示一行状态；控制面板顶部也会显示同一行。缺项只给一句人话，不抛异常栈：

| 检查项 | 通过条件 | 缺了怎么办（人话） |
|---|---|---|
| WebView2 运行时 | 能读到版本（或配置 `overlay_backend=tk`） | “这台电脑缺 WebView2 运行时：打开 https://developer.microsoft.com/microsoft-edge/webview2/ 下载常青版运行时装一下（装完重启本程序）。现在会先用静态兜底界面，打断和三个问题仍然有效。” |
| 中文字体 | 内置站酷快乐体可加载；缺失时系统字体可兜底 | “缺少中文字体，中文会变方块；把 assets\fonts\ZCOOLKuaiLe-Regular.ttf 放回程序目录后重启。” |
| 配置目录可写 | 在数据目录写/读/删一个探针文件 | “数据目录写不进去（路径）。可能是权限或安全软件拦截；换有写权限的账号/目录，或让安全软件放行。” |
| 打断界面文件 | ≥20000 字节、含 `GuardScreen` 与 `#screen`、与随附 SHA-256 清单一致 | “界面文件缺失/太小/与清单不一致；把分发目录里的 assets 整个拷回来。” |

自检**不会**自动安装任何组件、不会弹系统对话框、不会改系统设置；状态只落日志 + 托盘一行。
源码里也可以单独跑：`run.py --selfcheck`（输出 JSON，退出码 0=通过 / 2=有缺项）。

### 3.7 导出诊断包（出问题时能被查到）

托盘右键 →「导出诊断包…」（控制面板底部也有同名按钮；命令行等价：`run.py --export-diagnostics [目录]`）。

- 选保存目录，**默认桌面**；点取消就不生成。文件名 `TabbitGuard-diagnostics-YYYYMMDD-HHMMSS.zip`，重名自动加 `-1`。
- **只写本地文件，不联网、不上传**；导出后托盘通知 + 控制面板一行显示完整路径（`status.app.diagnostics.note`）。
- zip 里只放排障必需的东西：

| 条目 | 内容 | 读不到时 |
|---|---|---|
| `README.txt` | 三句话（这是什么 / 给谁看 / 包含哪些）+ 清单 + 缺失清单 + 脱敏说明 | 总是有 |
| `logs/guard.log`（含滚动备份） | 人读日志：启动参数、自检摘要、界面降级原因、WebView2 宿主 stderr、导出记录（竞态/逐事件细节在 `events.jsonl`） | 记“该项缺失”，继续打包 |
| `events.jsonl` | 最近 7 天事件（`--diagnostics-days N` 可改；坏行跳过） | 同上 |
| `config.sanitized.json` | 当前配置，**导出前先脱敏** | 配置不存在则用运行时默认值，并注明 |
| `selfcheck.json` | 四项自检（WebView2/字体/配置可写/界面哈希） | 重新执行失败则注明 |
| `ui-version.json` | 界面版本、字节数、sha256、与随附清单是否一致 | 缺文件则注明 |
| `system.json` | Windows 版本、Python、是否冻结、WebView2 版本、显示器数量/矩形/DPI/虚拟桌面、运行时配置 | 枚举失败则注明 |
| `screenshot-last-interrupt.png` | 最近一次打断的画面（`PrintWindow` 抓我们自己的全屏层，1280 宽，不含屏幕其它内容） | 还没打断过就注明缺失 |

脱敏按**键名**递归处理：`token / secret / password / api_key / access_key / credential / cookie / authorization / bearer / session_id / signature` 等整键剔除，
**路径类字段保留**（复现需要知道背景图在哪）。zip 内只写文件，不改原配置。

### 3.8 异常兜底（都不崩，原因进日志）

| 情况 | 行为 | 日志字段 |
|---|---|---|
| 界面文件缺失 | 启动时校验 `assets/guard-screen.html`，缺失直接走 tkinter 静态界面 | `overlay_fallback reason=html_missing: <路径>` |
| 界面文件损坏/被截断 | 体积 < 20 KB 或缺少 `window.GuardScreen` / `#screen` 节点 → 同样降级 | `overlay_fallback reason=html_corrupt: ...` |
| WebView2 Runtime 未安装 | 读注册表失败 → tkinter 静态界面（功能一个不少） | `overlay_fallback reason=webview2_missing` |
| 宿主起不来/启动超时 | 捕获异常 → tkinter 静态界面 | `overlay_fallback reason=webview2_start_failed: ...` |
| `config.json` 非法 JSON / 根不是对象 | 按默认值启动（间隔 20 分钟），**不覆盖原文件**；运行中改坏则忽略本次热更新、保留旧配置 | `config_invalid detail=...` |

降级只影响“长什么样”，计时、打断、延长、三问、日汇总全部照常。

### 3.9 密码门禁（打开浏览器前先验密码）

- **入口**：桌面快捷方式/开始菜单/任务栏统一指向 `TabbitGuard.exe --launch-browser`；
  无参数双击 exe 等同它。`--hidden` 只用于开机自启/托盘驻留，不弹密码。
- **顺序**：先出密码窗 → 进程内 PBKDF2 校验 → 才 `CreateProcess` 拉起浏览器。密码窗跑在入口进程里，
  守门员的计时与打断完全不受影响。
- **存储**：`%LOCALAPPDATA%\TabbitGuard\gate.dat`，只有 `PBKDF2-HMAC-SHA256(密码, 16 字节随机 salt, 210000 次)`
  的摘要 + salt + 版本，整段 JSON 再用 **DPAPI（当前用户）** 包成二进制；首次写入后用
  `icacls /inheritance:r /grant:r "%USERNAME%":F` 收紧并**复核 ACL 生效**。源码、日志、事件、诊断包、
  截图、提交里都没有明文。
- **输错/冷却/取消**：输错只说“再试一次”、不显示剩余次数、清空输入；连错 5 次冷却 30 秒
  （**只用单调时钟**，与墙钟/RTC 无关）；Esc/关闭/取消/空闲 60 秒 = 直接放弃，0 个浏览器进程。
- **一次校验本次有效**：浏览器已开时再点入口只置前，不重复问。
- **守门员不可用**：默认不拉起浏览器，并弹一个明确可操作的提示；
  **按住 Shift 再点入口** = 降级路：仍然要输对密码，直接拉起浏览器，但不启动守门员。
- **进程层只是补漏**：守门员运行时若有人绕过入口直开浏览器，只记 `gate_bypass_seen`，
  **永不杀进程**（宁可漏杀，避免误杀慢启动/子进程/更新器）。
- **忘记密码**：退出程序 → 删除 `%LOCALAPPDATA%\TabbitGuard\gate.dat` → 下次点入口重新设置；
  换用户/换机器时 DPAPI 解不开，等同“未设置”，不会把人锁死。
- **边界（诚实说明）**：守门员没在运行、又直接双击浏览器 exe 时挡不住。它是防手滑的软锁，
  不是防破解的安全产品。详见 [docs/password-gate-design.md](docs/password-gate-design.md)。

---

## 4. 架构与技术路线

```
run.py                     入口（一条命令启动 / 探针 / 预览 / 自启 / --launch-browser 密码门禁）
guard/
  gate_flow.py             入口强制层：置前 → 密码窗 → 守门员/Shift 降级 → auth_unlock → 拉起
  gate_store.py            PBKDF2 摘要 + DPAPI + ACL（gate.dat）
  gate_ui.py               密码窗/首次设置（Tk，掩码，冷却，空闲取消）
  auth_state.py            冷却/空闲纯逻辑（单调时钟）
  launcher.py              浏览器 exe 发现/拉起/置前
  procwatch.py             进程层补漏（授权票据，只记事件、永不杀进程）
  detect.py                进程预筛 + 可见窗口判定（Toolhelp32 + win32gui）
  machine.py               纯逻辑状态机 idle/counting/absent/interrupt/extend
  questions.py             三问阻断（QuitGate）
  store.py                 JSONL 事件、日汇总、state.json
  config.py                配置默认值 / 校验 / ConfigWatcher（SHA256 + 2s 轮询热更新）
  syspower.py              Win32 电源/锁屏监听（WM_POWERBROADCAST + WTS_SESSION_LOCK）
  dayview.py               日汇总（只读 quiz/*.jsonl）
  ipc.py                   单实例 + 127.0.0.1 JSON 行控制通道（验收/探针/面板）
  app.py                   主控：轮询→状态机→打断→三问；电源/配置/主题事件排空
  winutil.py               DPI、显示器枚举、虚拟桌面、抢前台、置顶
  ui/
    icons.py               浅/深托盘图标选择、窗口/exe 图标、AppUserModelID
    web_host.py            WebView2 宿主子进程（pywebview，约 200 行胶水）
    web_overlay.py         全屏层代理 + WebView2 运行时探测 + 兜底切换
    overlay.py             tkinter 全屏兜底（Pillow 预渲染静态图）
    daywindow.py           托盘「今日汇总」窗口（Tk，520×660）
    art.py / theme.py      Pillow 绘制（默认背景、兜底界面）
    panel.py / tray.py     控制面板、托盘
assets/
  guard-screen.html        自包含 HTML 界面（238,318 字节 / 232.7 KB；字体内联+子集；三问层/四档字号/高对比度/超宽屏适配/Canvas 动画）
  icons/                   app-icon.ico（七档内嵌）+ tray-on-light/dark-*
  fonts/ZCOOLKuaiLe-Regular.ttf + OFL.txt
tests/                     单元测试（detect/machine/questions/store/config/syspower/dayview）
tools/
  acceptance.py            端到端验收（13 步 × N 轮 + 场景 B/C/D/E/F/G/H/I）
  build_exe.py             用 csc 生成 TabbitGuard.exe（内嵌 ico）
  capture_shots.py         真实启动 + PrintWindow 截图（含托盘日汇总）
  measure_idle.py          10 分钟静置资源测量（主进程 + 宿主 CPU/内存）
  stability_6h.py          6 小时加速稳定性（18 轮 × 20 分钟）
  capture_background.py    自定义背景真机截图 + 像素断言
  fullscreen_competitor.py 造「独占全屏」窗口（WS_POPUP + topmost + 铺满），供场景 G/H 压盖/多屏验收
```

**全屏层**：HTML/CSS + Canvas 跑在 **WebView2** 里，pywebview 只做窗口与桥接；
无边框窗口铺满显示器，但**固定为非置顶**（`SetWindowPos(HWND_NOTOPMOST)`）、不抢焦点；
提醒的可见性靠“把浏览器最小化并持续按住”保证（提醒/锁定期间浏览器一被还原就再次最小化）；
多屏可用 `overlay_monitor` 改成只铺主屏或只铺鼠标所在屏（`active`），矩形永远取自单台显示器的 `rect`，不跨屏拼接。
**按需创建/销毁**：收起（延长/去学习）时直接关掉宿主进程与 WebView2，空闲时界面进程占用为 0；下一次打断冷启动约 4–10 秒——宿主在**后台线程**拉起，这段时间 Tk 主循环照常跑（计时/状态查询不卡），界面一就绪就挂上（真机 20 分钟一次，这点等待可接受）。
**兜底**：无 WebView2 或 pywebview 起不来 → 自动降级 Pillow 预渲染 + tkinter，延长 1–5 分钟 / 关闭 / 倒计时功能一个不少。

踩过的坑（已修，写在这里免得以后重踩）：
- 显示/隐藏必须走 pywebview 的 `window.show()/hide()`。直接对 HWND 调 `ShowWindow(SW_SHOW)`，WebView2 会认为窗口仍不可见、合成器不刷新——屏幕上是一片黑（截图也是黑的）。
- `hide()` 会阻塞调用线程若干秒，所以宿主里 stdin 读取和命令执行拆成两个线程（`_stdin_loop` 入队、`_cmd_worker` 执行），否则后续命令（例如第二次打断）会排队超时。
- 锁屏/休眠监听**不能用 message-only 窗口**（`HWND_MESSAGE` 收不到 `HWND_BROADCAST`）：改成顶层隐藏窗口 `WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`，不显示、不进任务栏，但能收到 `WM_POWERBROADCAST` 与 `WM_WTSSESSION_CHANGE`。

**锁屏/休眠语义**（写死，不猜）：锁屏或系统休眠期间**暂停计时**（`system_pause` 落盘），恢复后从暂停的地方继续（`system_resume`）；也就是说锁屏 30 分钟不会让你“多赚”30 分钟，也不会把这一轮 20 分钟重置。

---

## 5. 复用了哪些开源项目（实际选用 + 版本）

| 组件 | 实际选用 | 版本 | 许可证 | 用途 |
|---|---|---|---|---|
| 窗口/进程 API | **pywin32** | 311 | PSF | `EnumWindows` / `GetClassName` / `GetWindowThreadProcessId` / `SetWindowPos` |
| 进程快照 | **ctypes + Toolhelp32**（系统 API，无第三方库） | — | — | 枚举进程与父进程，排除子进程、多实例去重 |
| WebView2 宿主 | **pywebview** + **pythonnet** | 6.2.1 / 3.2.1 | BSD-3 / MIT | 承载自包含 HTML 全屏层 |
| WebView2 运行时 | **Microsoft Edge WebView2 Runtime**（系统自带） | 150.0.4078.83 | Microsoft 分发条款 | 渲染 HTML 界面，常驻内存远小于 QtWebEngine |
| 图像/兜底渲染 | **Pillow** | 11.3.0 | MIT-CMU (HPND) | 默认背景插画、tkinter 兜底静态图、超采样文字 |
| 可爱字体 | **ZCOOL KuaiLe 站酷快乐体** | Google Fonts 现行版 | OFL-1.1 | 全部界面文字（随包附带 OFL.txt） |
| 托盘/通知 | **pystray** | 0.19.5 | LGPLv3 | 托盘菜单、气泡通知 |
| 测试 | **pytest** | 8.4.2 | MIT | 单元测试 |

只借鉴设计、**未复用代码**的开源项目（许可证或平台不适用）：

| 项目 | 许可证 | 借鉴点 |
|---|---|---|
| [Stretchly](https://github.com/hovancik/stretchly) 6.6k★ | BSD-2 | 全屏休息提醒的交互与“严格模式”思路 |
| [Workrave](https://github.com/rcaelers/workrave) 1.8k★ | GPL-3.0 | 休息时限制输入的成熟做法 |
| [Pomatez](https://github.com/zidoro/pomatez) 4.9k★ | MIT | 全屏休息界面布局 |
| [Flowkeeper](https://github.com/flowkeeper-org/fk-desktop) | GPL-3.0 | Python 写全屏提醒的架构 |

被淘汰候选：PyGetWindow（2020 停更）、PySide6/QtWebEngine（安装 500 MB+、内存 100 MB+）、PyQt5（GPL/商业双授权）、customtkinter（新大版本、只够做对话框）、uiautomation（跨进程 UIA 几十毫秒~数秒，本需求不需要读标签栏）。
完整调研（含版本、体积、许可证出处）：[docs/research-oss.md](docs/research-oss.md)。

---

## 6. 测试与验收

### 6.1 单元测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

覆盖：窗口标题/进程解析、可见窗口判定、6 条边界、20 分钟/5 分钟缓冲/延长 1–5 分钟状态机、三问阻断、日汇总统计（`dayview`）、配置校验与热更新（`ConfigWatcher`）、电源/锁屏消息映射（`classify_power_message`）、首次运行自检四项（缺失提示/日志落盘）、同批命令顺序竞态（迟到 `overlay_ready`、双击延长重复、退出/休眠中打断）、诊断包（zip 可打开/必需项/假 token 剔除/缺项不失败）。

### 6.2 端到端验收（一条命令，可反复跑）

```powershell
.\.venv\Scripts\python.exe tools\acceptance.py --rounds 3            # WebView2 后端（源码）
.\.venv\Scripts\python.exe tools\acceptance.py --rounds 1 --backend tk  # tkinter 兜底
.\.venv\Scripts\python.exe tools\acceptance.py --exe "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --rounds 3  # 安装目录里的 exe
.\.venv\Scripts\python.exe tools\acceptance.py --exe "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe" --only J    # 只跑新用户首跑
.\.venv\Scripts\python.exe tools\acceptance.py --reset              # 清空验收工作目录
```

`--exe` 会把每轮的启动命令换成冻结后的 `TabbitGuard.exe`（cwd 为分发目录），其余断言完全一致；
场景 J 不传 `--data-dir`，而是把 `APPDATA` 指到一个全新的临时目录，走真正的默认数据目录路径。

每轮用**独立临时数据目录**（`%TEMP%\tabbit_guard_acceptance\round-N`），重复运行不污染真实数据；每轮打印 13 步表格，失败直接标出环节。Web 后端还会串跑场景 B/C/D/E/F/G/H/I/J，每个场景各自打印一步一行的明细表。

最近一次实测（2026-11-07，当前 HTML 界面 238,545 字节版，本机 WebView2 150.0.4078.83）：

```
pytest -q                              → 117 passed（含自检 5 条 + 竞态 5 条 + 诊断 9 条）
acceptance.py --rounds 3               → 3 轮 × 13/13 PASS
                                         场景 B 6/6 · C 5/5 · D 3/3 · E 6/6 · F 3/3 PASS
                                         场景 G 4/4 · H 4/4 · I 4/4 · J 6/6 · K 5/5 PASS
                                         合计 85/85 步，验收结论 PASS
acceptance.py --rounds 3 --exe "$env:LOCALAPPDATA\Programs\TabbitGuard\TabbitGuard.exe"
                                       → 3 轮 × 13/13 + B 6/6 · C 5/5 · D 3/3 · E 6/6 · F 3/3
                                         + G 4/4 · H 4/4 · I 4/4 + J 6/6 + K 5/5
                                         合计 85/85 步，验收结论 PASS（冻结程序，非源码）
acceptance.py --rounds 1 --backend tk  → 13/13 PASS
计时漂移：第 1 轮 0.77s / 第 2 轮 0.69s / 第 3 轮 0.82s（均 ≤ 2s 阈值）
```

| 步骤 | 校验内容 |
|---|---|
| 1 | 一条命令启动，控制通道可应答 |
| 2 | 模拟 Tabbit 可见窗口 → `counting` |
| **2a** | **锁屏/休眠暂停计时**：模拟 `lock` → `suspended=True` → 冻结 1.6s 后 `since_break` 不变（±0.3s）→ `unlock` → 计时恢复；`system_pause` / `system_resume` 事件与 `system.listener=True` 均已验证 |
| 3 | 到点全屏打断：rect=虚拟桌面、`topmost`、`foreground`、`overlay_count=1` |
| **3a** | **Alt+F4 拦截**：`PostMessage(hwnd, WM_CLOSE)` → 1.4s 后进程与覆盖层仍在、`overlay_count` 未变、事件里有 `close_blocked(reason=native_window_close)` |
| **3b** | **多屏/主屏有效区**：枚举显示器与 DPI，断言覆盖层矩形 == 虚拟桌面、覆盖 `primary_work_area()`（本机 `(0,0,1920,1050)`）、覆盖每台显示器 |
| 4 | 点「延长 3 分钟」→ 收起、`extends=1 / 3 分钟` |
| 5 | 延长到期再次打断：`overlay_count=2`、今日打断 2 次 |
| 6 | 点关闭 → 只打开三问（覆盖层/进程仍在）；绕开页面直接命令“关闭”→ 被拒绝并记 `close_blocked` |
| 7 | 页面里逐个回答三问 → 回传 `guard:answers` → 写入 `quiz\YYYY-MM-DD.jsonl` |
| 8 | 点「真的关掉」→ 进程退出 |
| 9 | 日汇总：观看时长（漂移 ≤2s）、打断 2 次、延长 1 次 3 分钟、答案 3 条、`record=quiz` 记录（good / 第 2 次打断 / 当天时长）、`build_dayview` 断言（interrupts=2、extends=1、last_extend=3）、state.json |
| 10 | 无残留进程/窗口（含全屏层宿主） |

> 13/13 = 上面 10 步 + 新增的 **2a / 3a / 3b** 三步。

另外八个场景（Web 后端自动跑）：

| 场景 | 覆盖内容 |
|---|---|
| B 劝阻分支 | 打断 → 答「否/是/否」（verdict=soft）→ 点「再给我 5 分钟」→ 覆盖层关闭、phase=extend、`kind=persuaded` 5 分钟 |
| C 强杀恢复 | 三问中途 `kill -9` → 手工写半截 quiz 行 → 重新启动 → 正常应答、坏行安全跳过、日汇总可读 |
| D 多屏/DPI | D1 枚举显示器/有效 DPI；D2/D3 用 `--force-device-scale-factor=1.25 / 1.5` 起 WebView2，断言 `devicePixelRatio`、CSS 屏幕尺寸（1536×864 / 1280×720）、物理矩形仍 1920×1080、`covers_bounds`、`effective_scale ≈ 1.25 / 1.5` |
| E 间隔热更新 | E1 以 20 分钟启动 → E2 计时到 40% → E3 写 config 改 25 分钟（不重启）→ E4 断言剩余时间 `≈ interval_seconds − since_break` 且记录 `config_reload` → E5 按新间隔到点打断（±1.5/+3s）并确认界面渲染 → E6 收尾退出 |
| F 异常兜底 | F1 `TABBIT_GUARD_HTML` 指向不存在/损坏文件 → 进程不崩、降级 tk 静态界面、全屏覆盖、日志 `overlay_fallback reason=html_missing` / `html_corrupt`；F2 `TABBIT_GUARD_NO_WEBVIEW2=1` → 同样降级、原因 `webview2_missing`；F3 写入非法 JSON 的 `config.json` → 正常启动、`interval_min=20` 默认值、事件 `config_invalid`、打断仍是 web + 全屏 |
| G 独占全屏压盖 | G1 启动并进入计时；G2 `tools/fullscreen_competitor.py` 造 `WS_POPUP` + topmost + 铺满虚拟桌面、且已抢到前台的窗口（等价 Tabbit 全屏视频）→ 到点打断后断言后端 web、按 `GetTopWindow`+`GetWindow(GW_HWNDNEXT)` 数出的 z 序里覆盖层在它之上、覆盖层 topmost 且是前台、1.2s 后（置顶重申循环跑过一轮）z 序仍不被反超，并 `PrintWindow` 截图；G3 用 `overlay_rect` 取「2 分钟」按钮页面坐标、按 `effective_scale` 换成物理坐标，`WindowFromPoint`+`GetAncestor(GA_ROOT)` 命中的必须是覆盖层（不是下面那层），点击后 `extends=1`、界面收起；G4 5 秒内原全屏窗口回到前台、topmost 未丢、rect 未被改 |
| H 双屏混合 DPI | 假布局：主屏 `[0,0,960,540]`@96dpi + 副屏 `[960,0,1920,1080]`@144dpi，活跃点固定 `(1400,300)`，`overlay_monitor=active`，WebView2 加 `--force-device-scale-factor=1.5`；H1 启动；H2 在主屏造普通窗口并抢前台 → 到点打断后断言覆盖层 rect == 副屏 `[960,0,1920,1080]`、与主屏 rect 零交集（不跨屏）、`effective_scale≈1.5`、CSS 视口宽 ≈ 640、topmost+前台，并截图；H3 副屏界面点击生效；H4 主屏那个窗口仍在、rect 未变、前台已恢复 |
| I 休眠唤醒 | I1 启动并计时到本轮 85%；I2 注入 `power_event suspend` → 4.5 秒后 `since_break` 差 ≤0.3s（休眠时间不计入）、仍 suspended、无覆盖层；I3 注入 `resume` → 唤醒后第一次打断必须 `backend=web`（不是降级静态页）、rect=虚拟桌面、`overlay_count=1`、topmost+前台；I4 点「去学习」后 `next_interrupt_in ≥ 5 分钟`（按 `time_scale` 折算），再等 5 秒（=5 分钟模拟时间）无第二次弹窗、`overlay_count` 仍为 1，且事件里有 `system_pause(reason=suspend)` / `system_resume` |
| J 新用户首跑 | 不传 `--data-dir`、`APPDATA` 指向全新临时目录：J1 启动并创建默认数据目录；J2 四项自检全通过且 `type=selfcheck` 已落盘；J3 空数据日汇总（今日 0 分钟/0 次打断/0 次延长）打开窗口不崩、`dayview.has_data=False`；J4 首次打断后端为 web、点延长 1 分钟生效并收起；J5 未答完三问不能退出 → 答完（是/是/否）后进程 exit=0；J6 quiz JSONL 落盘答案 `(True, True, False)` + `quit` 事件 |

场景 D 实测（本机单屏 1920×1080@96dpi）：

```
D1  1 台：\\.\DISPLAY1 1920x1080@96dpi/主；主屏有效区 (0, 0, 1920, 1050)
D2  x1.25：dpr=1.25；CSS 屏幕 1536x864；视口 1524x834；物理 1920x1080，比例 1.2598
D3  x1.5 ：dpr=1.5 ；CSS 屏幕 1280x720；视口 1270x694；物理 1920x1080，比例 1.5118
```

场景 E 实测：改 25 分钟后剩余 13.7s（期望 13.7s，`25×60×0.015 − 已计时 8.8s`），下一轮在 13.9s 到点打断。

场景 G/H/I 实测（同一命令自动跑，明细表见 `docs\acceptance.txt`）：

```
G 独占全屏压盖
  G2  GetTopWindow 数 z 序：overlay_z=27 < competitor_z=30（越小越靠上）；
      覆盖层 topmost=True、GetForegroundWindow()==覆盖层 hwnd；1.2s 后重申置顶仍在上层
      截图：1920×1080，下层是 WS_POPUP+topmost+铺满的全屏窗口
  G3  页面「2 分钟」按钮 CSS 坐标 → 按 effective_scale 换物理坐标 (286,502)；
      WindowFromPoint+GetAncestor(GA_ROOT) 命中覆盖层（不是下层的全屏窗口），点击后 extends=1、phase=extend
  G4  收起 5s 内原全屏窗口回到前台、topmost 未丢、rect 仍 [0, 0, 1920, 1080]（未被改尺寸）

H 双屏混合 DPI（假布局：主屏 [0,0,960,540]@96dpi + 副屏 [960,0,1920,1080]@144dpi，活跃点 (1400,300)）
  H2  覆盖层实际 rect=[960, 0, 1920, 1080]（=活跃副屏），与主屏 rect 交集为空（不跨屏）；
      物理宽 960 / CSS 视口宽 640 / devicePixelRatio=1.5（effective_scale≈1.5），topmost+前台
  H3  副屏界面点「2 分钟」→ extends=1、界面收起
  H4  主屏那个普通窗口 rect=[60, 60, 780, 460] 未变，前台已还给主屏窗口

I 休眠→唤醒首次打断
  I2  注入 suspend 4.5s：since_break 冻结在 15.6s（差 ≤0.3s，休眠时间不计入），期间无覆盖层
  I3  注入 resume 后第一次打断：backend=web（不是降级静态页）、rect=[0, 0, 1920, 1080]、
      topmost+前台、overlay_count=1；计时从 15.6s 继续
  I4  点「去学习」后下一轮 next_interrupt_in=17.5s（≥5 分钟模拟值 4.5s）；
      再等 5s 无第二次弹窗，overlay_count 仍为 1
```

结果存档：[docs/acceptance.txt](docs/acceptance.txt)（源码）与 [docs/acceptance-exe.txt](docs/acceptance-exe.txt)（分发 exe）。

**时间压缩剧本（场景 L）**：不真等 20 分钟，用 `--only L,M` 跑完整剧本。时间只在验收目录的
`config.json` 注入（`time_scale=20/1200` → 20 秒代表 20 分钟，1 分钟 = 1 秒），生产默认
20 分钟 / 5 分钟不变，由 `tests/test_config.py::test_production_defaults_are_20_and_5` 守门。
断言全部读状态/窗口几何/落盘账本：覆盖层 rect=虚拟桌面、topmost+`GetForegroundWindow` 落在覆盖层、
延长按选择写进 `extra_left`/`granted_seconds`、未答三问时 Alt+F4 与旁路都退不出去。
明细表见 [docs/script-e2e.txt](docs/script-e2e.txt)；授权边界见 [DECISIONS.md](DECISIONS.md)。

**时钟跳变（场景 M）**：本机 2026-11-07 真实发生过一次 +10h35m45s 校时跳变。计时全部走单调时钟，
`clock.detect_jump()` 只记录 `clock_jump` 事件（不打断、不清零）；注入 ±38145s 实测“未立刻弹窗、
累计 6.1s→7.6s 不重置、到点仍在 20s 打断、今日统计不清零”。

### 6.3 哪些是自动化验证过的 / 哪些必须手点

| 已自动化验证 | 必须人工确认 |
|---|---|
| 判定逻辑：可见窗口/最小化/多实例/关窗但进程常驻/开机已在跑/崩溃重启 | 真实桌面上打断时**是否真的抢到焦点**（自动化只能查 `GetForegroundWindow()` 是否等于覆盖层，前台锁在真实用户操作下可能有差异） |
| 计时状态机：20 分钟、5 分钟缓冲、延长 1–5 分钟、漂移 ≤2s | 真·DX 独占全屏 / UAC 安全桌面（模拟 `WS_POPUP`+topmost 全屏已由 G 断言可压，DX 独占由 Windows 本身排除） |
| 三问阻断：未答完点退出无效、答完才退出 | 全屏界面在**真机多显示器 + 混合 DPI**下的观感（rect/缩放已由 H 断言，缩放模糊/接缝仍需人眼看） |
| **Alt+F4 拦截**（`WM_CLOSE` 投递后进程与覆盖层仍在 + `close_blocked` 事件） | 托盘图标、气泡通知的实际观感（浅/深已按 `SystemUsesLightTheme` 自动切换，观感需人眼） |
| **多屏 / 主屏有效区覆盖 / 125%·150% 虚拟缩放尺寸**（D1–D3） | 任务管理器强杀进程后能否自愈（需重启程序/看门狗） |
| **锁屏/休眠暂停计时**（模拟 `lock`/`unlock` 事件 + 事件落盘） | 真实合盖休眠/远程桌面断连时的行为（已用 Win32 监听，模拟事件覆盖语义，真机断电级休眠无法自动化） |
| 日汇总与答案落盘格式、`build_dayview` 读数 | 日汇总窗口在 4K/高 DPI 下的观感（Tk 已按系统 DPI 缩放） |
| 间隔热更新（改 config 后剩余时间按新值重算，E1–E5） | — |
| **异常兜底**（界面缺失/损坏、WebView2 缺失、配置非法 JSON → 降级静态界面 + 日志原因，F1–F3） | 真机卸载 WebView2 后的观感（已用环境变量模拟同一条降级路径） |
| **独占全屏压盖**（z 序在模拟全屏窗口之上、topmost+前台、按钮物理坐标命中覆盖层、点击生效、结束后原窗口回前台，G1–G4） | — |
| **活跃屏 + 混合 DPI**（两块屏 rect、覆盖层只落在活跃副屏且与主屏零交集、150% 缩放下的物理/CSS 尺寸，H1–H4） | — |
| **休眠→唤醒首次打断**（界面非降级、休眠不计时、唤醒后 5 分钟内不连弹，I1–I4） | — |
| **新用户首次运行**（冻结 exe + 全新 APPDATA：四项自检落盘、空数据日汇总、首次打断/延长、三问才放行、答案落盘，J1–J6） | 托盘自检行与面板行的**观感**（内容已由 status 断言，排版需人眼） |
| **导出诊断包**（打断抓图落盘、zip 能打开且必需项齐全、假 token/密码/cookie 真被剔除、路径保留、空目录缺项也打包，K1–K5） | zip 里截图的观感（只截程序自己的全屏层，尺寸/体积已断言） |
| 无残留进程/窗口、无重复弹窗 | — |
| 真实 Tabbit 探测（关窗后判定“未在用”） | — |
| 强杀后重启读取半截 quiz（场景 C） | — |

### 6.4 真实证据

本机实测结果（2026-11-06/07，Windows + WebView2 150.0.4078.83）：

| 证据 | 内容 |
|---|---|
| [docs/live-interrupt.png](docs/live-interrupt.png) | 真实启动后 `PrintWindow` 抓的全屏打断界面（1920×1080，新版界面：可爱标题 + 1–5 分钟胶囊按钮 + 关闭程序 + 今日统计 + 时段文案） |
| [docs/live-quiz.png](docs/live-quiz.png) | 三问层第 1/3 问（背景模糊、是/否选项、下一题） |
| [docs/live-quiz-result.png](docs/live-quiz-result.png) | 结论不够好时的劝阻页（「再给我 5 分钟」+「真的关掉」） |
| [docs/tray-summary.png](docs/tray-summary.png) | 托盘菜单「今日汇总」打开的窗口：1 小时 05 分 / 打断 3 次 / 三问答案分布 / 最近一次延长 5 分钟 |
| [docs/live-background.png](docs/live-background.png) | 自定义背景真机截图（绿底测试图经 `setBackground("D:\...")` 铺满，四角像素断言通过，见 [docs/background-check.txt](docs/background-check.txt)） |
| [docs/live-gate.png](docs/live-gate.png) | tkinter 兜底后端的三问退出界面 |
| [docs/fullscreen-overlay.png](docs/fullscreen-overlay.png) | 场景 G：下面压着 topmost + `WS_POPUP` + 1920×1080 的「全屏视频」窗口，打断层仍然整屏渲染，按钮区可点（1920×1080） |
| [docs/mixed-dpi-overlay.png](docs/mixed-dpi-overlay.png) | 场景 H：活跃屏是 150% DPI 的副屏，覆盖层只铺这块竖屏（960×1080），界面按 CSS 640 宽排版、无跨屏拼接 |
| [docs/acceptance.txt](docs/acceptance.txt) | Web 后端（源码）3 轮 × 13/13 + 场景 B 6/6 + C 5/5 + D 3/3 + E 6/6 + F 3/3 + G 4/4 + H 4/4 + I 4/4 全 PASS |
| [docs/acceptance-exe.txt](docs/acceptance-exe.txt) | **冻结后的安装目录 exe（`%LOCALAPPDATA%\Programs\TabbitGuard\TabbitGuard.exe`）** 跑 3 轮 × 13/13 + B 6/6 + C 5/5 + D 3/3 + E 6/6 + F 3/3 + G 4/4 + H 4/4 + I 4/4 + **J 新用户首跑 6/6** + **K 导出诊断包 5/5**，合计 85/85 步 PASS |
| [docs/script-e2e.txt](docs/script-e2e.txt) | **时间压缩剧本**：场景 L 18/18（20 秒代表 20 分钟：到点打断→5 分钟应急→延长 1/2/3/4/5→再打断→三问阻断→答题退出）+ 场景 M 6/6（真实发生过的 +10h35m45s 时钟跳变容错）；源码与新冻结 exe 各跑一遍，exe 24/24 PASS |
| [docs/acceptance-src-lm.txt](docs/acceptance-src-lm.txt) / [docs/acceptance-exe-lm.txt](docs/acceptance-exe-lm.txt) | 场景 L+M 的原始输出（源码 / 本轮新冻结 exe，各 24/24） |
| [docs/diagnostics-sample.zip](docs/diagnostics-sample.zip) | 场景 K 导出的真实诊断包（8 个条目，含 177 KB 打断画面截图；配置里的假 `sk-FAKE-…` 令牌与 `hunter2` 密码已剔除，背景图路径保留） |
| [docs/diagnostics.txt](docs/diagnostics.txt) | 导出路径、zip 内容清单与体积、脱敏断言（假 token/密码/cookie 全部消失）、空数据目录“缺项也打包”的结果 |
| [docs/first-run.txt](docs/first-run.txt) | 空数据首跑明细：全新 `APPDATA` → 自检 4/4 → 今日 0 分钟不崩 → 首次打断（web）→ 延长 1 分钟 → 三问后 exit=0 → quiz 落盘 `(True, True, False)` |
| [docs/dist-selfcheck.txt](docs/dist-selfcheck.txt) | 分发目录清单 + 冻结 exe 的四项自检实测（4/4）+ 离屏渲染 863 KB PNG + “无 tests/tools/.venv/源码”检查 |
| [docs/dist-preview.png](docs/dist-preview.png) | 冻结 exe `--preview` 离屏渲染的打断界面（证明分发目录自带的新界面能独立出图） |
| [docs/acceptance-tk.txt](docs/acceptance-tk.txt) | tk 兜底后端 1 轮 13/13 PASS |
| [docs/pytest.txt](docs/pytest.txt) | `124 passed`（新增时钟跳变容错与生产默认值守门） |
| [docs/stability-last-interrupt.png](docs/stability-last-interrupt.png) | 6 小时加速跑的第 18 次打断界面（每轮收起即销毁宿主，第 N 次仍正常渲染） |
| [docs/idle-resources.txt](docs/idle-resources.txt) | 空转 10 分钟采样：主进程 47.6 MB / 0.343%，WebView2 宿主始终为 0 个 |
| [docs/live-probe.txt](docs/live-probe.txt) | 真实 Tabbit 进程/窗口探测（关窗后 13 个进程、0 可见窗口 → 判定未在用） |
| [docs/resources.txt](docs/resources.txt) | 常驻 46.9 MB / 空转 CPU 0.10% / 浏览中 0.47%（2 个进程） |

### 6.5 空闲资源（10 分钟静置）

用 `tools/measure_idle.py` 真机跑：启动 → 强制打断一次（确认宿主存在）→「去学习」收起（宿主销毁）→ 静置 10 分钟，每 5 秒采样主进程 CPU/内存 + 子进程数。

```
[打断显示时] WebView2 全家族（宿主 + msedgewebview2 子进程）441.2 MB（参考值）
[收起后]     子进程数=0（宿主已销毁，空闲不常驻）
[静置 10 分钟] 主进程：120 个样本，CPU 均值 0.343%（最大 1.246%），内存均值 47.6 MB（峰值 47.6 MB）
[静置 10 分钟] WebView2 宿主：0 个样本；宿主进程数恒为 0
[趋势]       主进程内存 首分钟均值 47.6 MB → 末分钟均值 47.6 MB（差 +0.0 MB）
```

结论：**覆盖层收起后宿主进程为 0**——改为按需创建/销毁（不再保留隐藏宿主等下一次打断）；空闲只剩主进程 ~47.6 MB、单核 0.34%（其中大部分是 2 次/秒的窗口枚举）。证据：[docs/idle-resources.txt](docs/idle-resources.txt)。

### 6.6 6 小时加速稳定性

`tools/stability_6h.py`：18 轮 × 20 分钟 = 6 小时（`time_scale=0.02`，每轮 24 秒），每轮真弹一次覆盖层再收起，同时采样主进程 RSS 与 `tracemalloc` 分配点（`TABBIT_GUARD_TRACE_MEM=1`）。

```
模拟时长：18 × 20 分钟 = 6 小时（time_scale=0.02，每轮 24s）
打断次数：18；每轮覆盖层均正常显示（web 后端 + 全屏矩形），第 18 轮截图已保存
计时漂移：均值 0.26s，最大 0.60s（阈值 2s）
主进程内存（开 tracemalloc）：62.5 MB（第 1 轮）→ 80.4 MB（第 18 轮）；第 2 轮起就在 78.4–80.4 平台
宿主进程：每轮收起后子进程数均为 0（按需销毁，无残留）
Python 分配总量（tracemalloc）：7.27 MB → 7.51 MB（+0.25 MB）；gc 对象 25616 → 25612（不增）
仍在增长的分配点（>50 KB）：仅 tracemalloc.py:193 / tracemalloc.py:67（+93/+125 KB，是 tracemalloc 自己保存快照的开销）
```

结论：**没有对象泄漏**——Python 堆 6 小时只涨 0.25 MB、gc 对象数量持平，唯一增长点是诊断工具自身；
RSS 的 +18 MB 是第一次打断时 WebView2/Chromium 进程池把内存拉高后的**分配器高水位**（不开 tracemalloc 的对照跑为 47.2 → 49.4 MB，第 15 轮后稳定在 49.1–49.4），第 N 次打断后界面仍正常显示（末轮截图 [docs/stability-last-interrupt.png](docs/stability-last-interrupt.png)）。
结果存档：[docs/stability-6h.txt](docs/stability-6h.txt)。

截图说明：WebView2 硬件合成的内容用 `ImageGrab` 只能抓到黑屏或旧帧，所以 `tools/capture_shots.py` 用 `PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2)` 抓窗口本体。重拍命令：`.\.venv\Scripts\python.exe tools\capture_shots.py`。

### 6.7 同批命令顺序排查（竞态）

控制通道是队列，同一批到达的命令按 FIFO 执行；下面把“顺序反过来会失效”的组合逐个扫了一遍：

| 同批顺序 | 原行为 | 处理 |
|---|---|---|
| `set_presence(True)` + `interrupt` | 先伪造在线再手动打断：打断会把 phase 从 `counting` 重置，偶发少一次打断 | **已修**：`debug_interrupt` 先 `session_active` 检查，必要时补一次 `tick(now, True)` 再 `fire_interrupt`（见 `guard/app.py::debug_interrupt`） |
| `quit` + 迟到的 `overlay_ready` | 三问界面已经打开，后台才把全屏层挂上去：层压住问卷、退出后还残留一个宿主 | **已修**：`_attach_overlay` 在 `_quitting` / `gate_open` / `overlay` 已存在时直接 `close()` 并记 `overlay_discarded(reason=...)` |
| `shutdown_force` + `interrupt` | 进程正在退出，仍拉起一次覆盖层（宿主变孤儿） | **已修**：`debug_interrupt` / `show_interrupt` 在 `_quitting` 时直接返回 |
| `suspend` + `interrupt` | 锁屏/休眠中弹全屏层（用户看不到，唤醒后残留） | **已修**：`debug_interrupt` 在 `suspended` 时直接返回 |
| 页面同一批两次 `extend`（双击） | 第一下已收起界面，第二下继续执行 → 延长记两次 | **已修**：`_drain_overlay_actions` 每处理完一个事件就核对 `self.overlay` 是否还是同一个对象，变了就丢弃本批剩余事件并记 `overlay_action_dropped` |
| `overlay_click` + `overlay_action` 同批 | 两条路径各执行一次延长 | **已排查**：命令层每条都重新校验 `if self.overlay`，界面收起后为 `None`，第二条自动无效；事件层由上一条修复兜住 |
| `set_presence(False)` + `interrupt` | 先判定掉线再手动打断 | **已排查**：下一 tick 只会结束会话，界面保留待答，不会重复弹也不崩 |
| `gate_click` + `quit` 同批 | 答完退出后还有点击 | **已排查**：`finish_quit` 把 `gate_window` 置空，后续点击被 `if self.gate_window` 拦掉 |
| `power_event resume` 早于 `suspend` | 顺序反了 | **已排查**：`apply_power_event` 对“没在暂停时收到恢复”按 no-op 处理，不改变计时 |

回归测试：`tests/test_app_races.py`（5 条，覆盖迟到 overlay、重复动作、退出/休眠中打断）。

---

## 7. 风险清单

| 风险 | 当前状态 | 未处理的影响 |
|---|---|---|
| 多显示器 + 混合 DPI | **已处理并自动化验证**：进程启动即 PerMonitorV2；覆盖层默认按虚拟桌面 `(SM_XVIRTUALSCREEN…)` 铺满，也可用 `overlay_monitor=primary/active` 只铺主屏或鼠标所在屏。场景 D 用 125%/150% 虚拟缩放实测 dpr 与 CSS 尺寸；场景 H 用双屏假布局（96dpi 主屏 + 144dpi 副屏）实测覆盖层只落在活跃副屏、与主屏零交集、150% 下 CSS 视口正确 | 极端混合缩放（如 100% + 250%）下个别显示器可能有 1–2 px 接缝 |
| 独占全屏 3D / 播放器 | **已验证可压住常见全屏窗口**：`HWND_TOPMOST` 每秒重申 + 抢前台 + 宿主每 1s 校正焦点。场景 G 用 `WS_POPUP` + topmost + 铺满 1920×1080 的窗口模拟 Tabbit 全屏视频，z 序在前台之上、按钮命中覆盖层、结束后原窗口回前台 | 真独占全屏（DX 独占、UAC 安全桌面）仍无法覆盖，这是 Windows 限制 |
| 任务管理器强杀 | **未处理**（无看门狗进程） | 被强杀后守门员消失，需重启或依赖开机自启；不会记录本次退出三问 |
| Tabbit 升级改窗口特征 | **已缓解**：进程名/窗口类可配置；窗口类未命中时退回「任意可见窗口」；进程名支持多值 | 若同时改名 + 换类名，需改 `config.json`（探针会显示“未检测到”） |
| UIPI / 权限边界 | **已处理**：普通用户权限运行即可；不安装键盘钩子、不注入进程 | 以管理员身份运行的窗口（如某些游戏/安装器）可能压住覆盖层；反之管理员运行的 Guard 不受限 |
| Alt+F4 / 关闭按钮 | **已处理并自动化验证**：宿主拦截原生 `WM_CLOSE` 并记 `close_blocked`；三问未答完不允许退出 | 任务管理器「结束任务」/强杀仍可绕过（Windows 层面无法拦） |
| 锁屏 / 休眠期间计时语义 | **已处理并自动化验证**：订阅 `WM_POWERBROADCAST` + `WM_WTSSESSION_LOCK`，**锁屏/休眠期间暂停计时，恢复后继续**；模拟事件断言状态切换与事件落盘 | 若 WTS 注册失败（极少见）会降级为只在 `WM_POWERBROADCAST` 生效，日志里有 `power_listener ok=False` |

---

## 8. 常见问题

- **探针显示“未检测到”**：先开 Tabbit；若确实开着，用 `run.py --probe` 看 `reason`（“无可见窗口”=所有窗口都最小化/关了；进程名不对就在面板里改）。
- **打断界面没出现/闪一下**：看 `logs\guard.log` 是否有 `[overlay] WebView2 后端不可用，退回 tkinter`；把 `overlay_backend` 改成 `"tk"` 即可用兜底。
- **想临时不打断**：面板里把间隔调大；**没有**“一键暂停”这种后门，避免自己骗自己。
- **想看今天到底看了多久**：托盘右键 →「今日汇总（今天看了多久）」；数据来自 `%APPDATA%\TabbitGuard\quiz\今天日期.jsonl`，删掉这个文件就等于把今天清零（`run.py --reset-today` 是同一件事）。
- **改间隔后没变化？** 确认改的是 `%APPDATA%\TabbitGuard\config.json` 而不是项目目录里的；程序 2 秒内会读到，日志里能看到 `config_reload`。
- **锁屏/休眠时会继续计时吗？** 不会。锁屏或休眠期间暂停，解锁/唤醒后从暂停处继续，日志里成对出现 `system_pause` / `system_resume`。
- **换机器**：重新建 venv + `pip install -r requirements.txt`，`assets/` 与 `guard/` 一起复制即可。
