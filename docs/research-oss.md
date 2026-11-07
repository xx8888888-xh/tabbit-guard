# TEDx Guard 可复用开源组件调研（2026-11-06）

目标：Windows 10/11 + Python 3.11，轻量常驻，检测 Tabbit 前台标签含 “TEDx” 时计时，每 20 分钟弹出真全屏置顶提醒。
版本/许可证均来自 PyPI、GitHub API、官方仓库；无法核实的明确标注。

## 1. 前台窗口 / 标题检测

| 项目/库 | 版本 | 许可证 | 体积 | 是否适合 | 用途 |
|---|---|---|---|---|---|
| pywin32 | 312（2026-06-04，含 cp311 win_amd64） | PSF | wheel 6.9 MB，安装约 30 MB | ✅ 首选 | `GetForegroundWindow`、`GetWindowTextW`、`GetWindowThreadProcessId` |
| PyWinCtl | 0.4.1（2024-09-23；仓库 2026-07 仍有提交） | BSD | wheel 63.2 kB（另装 pywin32） | ✅ 可选 | `getActiveWindow().title` 一行搞定，含 watchdog |
| PyGetWindow | 0.0.9（2020-10-04） | BSD | 数十 kB | ❌ | 已停更 6 年，勿用 |
| uiautomation | 2.0.29（2025-08-05） | Apache-2.0 | wheel 199 kB（另装 comtypes） | ⚠️ 仅备用 | 读 Chromium 标签栏、窗口标题取不到时兜底 |
| psutil | 7.2.2 | BSD-3 | wheel 约 1 MB | ✅ | 校验前台进程名是否 `Tabbit Browser.exe` |

链接：https://pypi.org/project/pywin32/ ；https://github.com/mhammond/pywin32 ；https://pypi.org/project/PyWinCtl/ ；https://github.com/Kalmat/PyWinCtl ；https://pypi.org/project/PyGetWindow/ ；https://pypi.org/project/uiautomation/ ；https://github.com/yinkaisheng/Python-UIAutomation-for-Windows ；https://pypi.org/project/psutil/

要点：
- **标题长度**：`GetWindowTextW` 没有 255 字符硬限制，长度由调用方 buffer 决定；正确写法是先 `GetWindowTextLengthW` 再分配（PyWinCtl 已这样做）。给 1024 字符足够。
- **标题语义**：Chromium 顶层窗口标题 = 当前前台标签标题 + “ - Tabbit”，所以“是否 TEDx”只需 `title.lower().find("tedx") >= 0`。极端长标题可能被 Chromium 自身截断（Tabbit 未实测）。
- **必须校验进程**：先 `GetWindowThreadProcessId` → `psutil.Process(pid).name()` 等于 Tabbit，避免别的窗口标题误命中。
- **DPI**：取标题不受 DPI 影响；受影响的是全屏覆盖层（见 §2）。进程启动即调 `ctypes.windll.shcore.SetProcessDpiAwareness(2)`（PerMonitorV2），否则 150% 缩放下覆盖层尺寸错误。
- **开销**：1 秒轮询一次 `GetForegroundWindow` + 标题，CPU 基本为 0；不要 100 ms 级轮询，也不要每次轮询全量枚举窗口。
- **陷阱**：覆盖层弹出后前台进程变成自己 → 计时必须暂停；切到别的应用同样暂停。

## 2. 真全屏、置顶覆盖层

| 项目/库 | 版本 | 许可证 | 体积 | 是否适合 | 用途 |
|---|---|---|---|---|---|
| tkinter（stdlib） | Python 3.11 自带 | PSF | 0 | ✅ 首选 | 无边框全屏窗口，承载一张预渲染图 |
| customtkinter | 6.0.0（2026-06-25） | MIT | 约 1–2 MB | ⚠️ 可选 | 只有“退出问卷”对话框值得用；6.0 是新大版本，慎用 |
| PySide6 / Essentials | 6.11.2 / 6.12.0 | LGPLv3 / GPLv2 / 商业 | Essentials wheel 82.2 MB，全量安装 500 MB+ | ❌ | 效果最好但体积/冷启动完全不划算 |
| pywebview | 6.2.1（2026-04-15） | BSD-3 | wheel 525.5 kB，另需 pythonnet + Edge WebView2 运行时 | ❌ | HTML/CSS 好看，但内存 100 MB+，Win10 需装 WebView2 |
| PyQt5 | 版本未核实 | GPLv3 / 商业 | 数十 MB | ❌ | GPL 传染，闭源分发需买商业授权 |
| Stretchly | 6.6k★，2026-11 活跃 | BSD-2-Clause | Electron | 仅参考 | 休息全屏提醒、严格模式 UX |
| Workrave | 1.8k★，2026-11 活跃 | GPL-3.0 | C++，有 Windows 版 | 仅参考 | 休息时限制输入的成熟做法（GPL，勿抄代码） |
| Pomatez | 4.9k★，2026-05 | MIT | Electron/TS | 仅参考 | 全屏休息，但官方注明不支持多显示器 |
| Flowkeeper（fk-desktop） | 270★，2026-10 | GPL-3.0 | Python/Qt | 仅参考 | Python 写全屏休息通知的架构 |

链接：https://pypi.org/project/customtkinter/ ；https://pypi.org/project/PySide6/ ；https://pypi.org/project/PySide6-Essentials/ ；https://pypi.org/project/pywebview/ ；https://github.com/r0x0r/pywebview ；https://github.com/hovancik/stretchly ；https://github.com/rcaelers/workrave ；https://github.com/zidoro/pomatez ；https://github.com/flowkeeper-org/fk-desktop
Win32：https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setforegroundwindow ；https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setwindowpos ；https://learn.microsoft.com/en-us/windows/win32/hidpi/setting-the-default-dpi-awareness-for-a-process

实现要点：
- `overrideredirect(True)` + `geometry(f"{w}x{h}+{x}+{y}")` 覆盖**整个虚拟桌面**（`GetSystemMetrics(SM_XVIRTUALSCREEN/SM_YVIRTUALSCREEN/…)`），这是多显示器“真全屏”的关键；`attributes('-fullscreen', True)` 只覆盖当前一块屏。
- 置顶：`attributes('-topmost', True)` 内部走 `SetWindowPos(HWND_TOPMOST)`；每 1–2 秒或收到 `<FocusOut>` 时再 `SetWindowPos(..., SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE)` 重申，否则会被别的置顶窗压住。
- 抢焦点：Win10/11 的 `SetForegroundWindow` 有前台锁，后台进程调用只会闪任务栏。可行组合：`AttachThreadInput(当前线程, 前台窗口线程, True)` → `BringWindowToTop` + `SetForegroundWindow` → 解除 attach；或模拟一次 Alt 键（`keybd_event(VK_MENU)`）后再调用。`AllowSetForegroundWindow(ASFW_ANY)` 只对“被授权的子进程”有效。即使失败，topmost 覆盖层仍然可见，只是焦点没抢到，可 50–100 ms 后 `focus_force()` 重试。
- 不要做全局键盘/鼠标钩子（`WH_KEYBOARD_LL`）来“锁死”：需要消息泵、易被杀软误报、Win 键/Alt+Tab 也挡不全。用“置顶 + 失焦即抢回”已足够，退出仍走 3 道问答。
- 无法覆盖 UAC 安全桌面、独占全屏游戏；这是 Windows 限制，接受即可。
- 没有可用的 Windows Python 屏保/OSD 现成库（pyosd 仅 Linux/X11 OSD，Windows 不可用），覆盖层自写反而最少依赖。

## 3. 系统托盘

| 项目/库 | 版本 | 许可证 | 体积 | 是否适合 | 用途 |
|---|---|---|---|---|---|
| pystray | 0.19.5（2023-09-17） | LGPLv3 | wheel 49.1 kB | ✅ 首选 | Windows 下用 ctypes 直接调 Shell_NotifyIcon，不依赖 pywin32 |
| infi.systray | 0.1.12.1（2025-01-11） | BSD | 约 9 kB | ⚠️ 备选 | 基于 pywin32，API 简单但示例仍是 Python 2 风格 |
| PyQt 托盘 | 随 Qt | GPL/商业/LGPL | 大 | ❌ | 会和 tkinter 双事件循环打架 |

链接：https://pypi.org/project/pystray/ ；https://github.com/moses-palmer/pystray ；https://pypi.org/project/infi.systray/ ；https://github.com/Infinidat/infi.systray

与 tkinter 集成：`icon.run_detached()` 起独立线程；菜单回调在托盘线程执行，必须 `root.after(0, fn)` 切回 Tk 主线程。LGPLv3 在 Python 里属“动态使用”，保留版权与许可证文件即可，无需开源本项目。

## 4. 高质量文字/图像合成

| 项目/库 | 版本 | 许可证 | 体积 | 是否适合 | 用途 |
|---|---|---|---|---|---|
| Pillow | 12.3.0（2026-07-01） | MIT-CMU (HPND) | win_amd64 wheel 约 7 MB | ✅ 首选 | 背景生成、文字渲染、圆角/阴影/模糊 |
| Meshy | 425★，2026-10 | **NOASSERTION** | Web/JS | ❌ 不可复用代码 | 只可参考配色；许可证不明 |
| 现成 Python mesh-gradient 库 | 无可维护项目（版本未核实） | — | — | ❌ | 自己 20 行实现更可靠 |

链接：https://pypi.org/project/pillow/ ；https://pillow.readthedocs.io/en/stable/ ；https://github.com/anup-a/meshy

Pillow 实践：
- 背景：生成 3×3 或 4×4 的低分辨率随机色块 → `resize(屏幕尺寸, Image.Resampling.BICUBIC)` → `GaussianBlur(8–20)`，即“mesh gradient”；再叠 `Image.radial_gradient("L")` + `ImageOps.colorize` 做柔光，必要时 `ImageChops.screen`。
- **最佳做法是构建期预生成 4–8 张 2560×1440 JPEG/WebP 随包分发**，运行时零 CPU；用户自定义图仅首次缩放并缓存。
- 文字：`ImageFont.truetype(path, size)` 直接读包内 TTF；2 倍尺寸渲染后 `LANCZOS` 缩小可让边缘更细腻；`stroke_width` 描边，`rounded_rectangle` 做半透明卡片，阴影用“偏移黑色副本 + GaussianBlur”。
- 内存：4K RGB 一帧 3840×2160 ≈ 24 MB，RGBA ≈ 33 MB；只保留“背景 + 合成后一张”，隐藏时 `del` 并 `gc.collect()`，空闲内存可控制在 60–80 MB。

## 5. 可爱风中文字体（可再分发）

| 字体 | 版本/更新 | 许可证 | 体积 | 是否适合 | 用途 |
|---|---|---|---|---|---|
| 站酷快乐体 ZCOOL KuaiLe | Google Fonts 现行版 | OFL-1.1 | **TTF 1.45 MB**（1,514,968 B） | ✅ 首选 | 大标题“去学习！”，圆润可爱、体积最小 |
| 站酷庆科黄油体 ZCOOL QingKe HuangYou | 现行版 | OFL-1.1 | TTF 7.94 MB | ✅ 可选 | 更粗更“奶油”，适合强调 |
| 猫啃珠圆体 MaokenZhuyuanTi | v1.00（2023-02-22） | OFL-1.1（官方页明确标注） | 版本未核实 | ✅ 可选 | 最萌的圆体标题；需从猫啃网下载，注意包内 OFL.txt |
| 霞鹜漫黑 LXGW Marker Gothic | 版本未核实（仓库 2026-11 活跃） | OFL-1.1 | 版本未核实 | ✅ 可选 | 马克笔手写感，适合正文短句 |
| 得意黑 Smiley Sans | v2.0.1（2024-02-07） | OFL-1.1 | 发布 zip 5.5 MB | ✅ 可选 | 现代窄斜黑体，适合大字号冲击力（不算“萌”） |
| 悠哉字体 Yozai | v0.868（2025-09-12） | OFL-1.1 | Regular TTF 14.9 MB | ⚠️ 偏大 | 手写可爱风，但 3 个字重全带会显著增大包体 |
| 霞鹜文楷 LXGW WenKai | v1.530（2026-10-17） | OFL-1.1 | Regular ≈26 MB | ❌ | 优雅正文体，不适合萌系，且太大 |
| 汉仪系列 | — | 多数商业授权（个别免费商用需逐款核对） | — | ❌ | 不适合随包分发 |

链接：
- https://fonts.google.com/specimen/ZCOOL+KuaiLe ；https://github.com/google/fonts/tree/main/ofl/zcoolkuaile
- https://fonts.google.com/specimen/ZCOOL+QingKe+HuangYou
- https://www.maoken.com/freefonts/17948.html
- https://github.com/lxgw/LxgwMarkerGothic
- https://github.com/atelier-anchor/smiley-sans
- https://github.com/lxgw/yozai-font
- https://github.com/lxgw/LxgwWenKai
- 许可证全文：https://openfontlicense.org

OFL-1.1 允许与软件捆绑、再分发、商用，但要求：保留版权声明、随包附 OFL 全文；不得单独售卖字体；修改版不得使用保留字体名（如“霞鹜”“悠哉”）。ZCOOL 字体以常用简体为主（具体字数未核实），生僻字需回退系统“微软雅黑”（系统字体可渲染，但不可打包）。

## 6. 通知

| 项目/库 | 版本 | 许可证 | 体积 | 是否适合 | 用途 |
|---|---|---|---|---|---|
| pystray `icon.notify()` | 0.19.5 | LGPLv3 | 0 | ✅ 首选 | Shell_NotifyIcon 气泡，Win10/11 显示为通知，无额外依赖 |
| windows-toasts | 0.1.3（日期未核实） | Apache-2.0 | 需 WinRT 投影依赖，偏大 | ❌ | 真 Toast，但对本项目过度 |
| plyer | 2.1.0 | MIT | 小 | ❌ 不需要 | 跨平台通知，Windows 后端能力有限 |

链接：https://pypi.org/project/windows-toasts/ ；https://pypi.org/project/plyer/ ；https://pystray.readthedocs.io/en/latest/usage.html

结论：有托盘就不需要第三方通知库。

## 7. 可参考/可 fork 的现成项目

| 项目 | Stars | 许可证 | 语言 | 最近更新 | 可复用性 |
|---|---|---|---|---|---|
| [ActivityWatch](https://github.com/ActivityWatch/activitywatch) | 13,501 | MPL-2.0 | Python | 2025-02（仓库 API） | 前台窗口标题采集思路可参考；MPL 文件级传染，改其文件需开源 |
| [Stretchly](https://github.com/hovancik/stretchly) | 6,640 | BSD-2-Clause | JS/Electron | 2026-11-05 | 全屏休息、严格模式、跳过惩罚 UX 最值得抄设计 |
| [Workrave](https://github.com/rcaelers/workrave) | 1,846 | GPL-3.0 | C++ | 2026-11-04 | 休息时限制输入的成熟方案；GPL，只可参考 |
| [Pomatez](https://github.com/zidoro/pomatez) | 4,923 | MIT | TS/Electron | 2026-05-19 | 全屏休息实现可读，但 Electron 且不支持多显示器 |
| [Flowkeeper](https://github.com/flowkeeper-org/fk-desktop) | 270 | GPL-3.0 | Python/Qt | 2026-10-07 | Python + 全屏休息，架构最接近；GPL 污染风险 |
| [SelfControl](https://github.com/SelfControlApp/selfcontrol) | 4,421 | GPL-3.0 | ObjC | 2026-06 | macOS 专用，Windows 不可用 |
| [foklumi](https://github.com/benodeveloper/foklumi) | 0 | MIT | Python/PySide6 | 2026-11-05 | 太新太小，无参考价值 |

**没有找到**“浏览器标签观看计时 + 强制全屏问答锁”完全对口的 Windows 开源项目；以上都只能借 UX，不能直接 fork。自研约 500–700 行是合理路径。

## 最终选型

1. **检测**：只用 `pywin32`（+ `psutil` 校验进程名），1 s 轮询前台窗口标题；不引入 PyWinCtl（省一层依赖），不默认用 UIA。
2. **覆盖层**：`tkinter` 无边框 + 虚拟桌面几何 + `-topmost` + `FocusOut` 重申；整屏内容由 Pillow 预渲染成一张图放进 Canvas，空闲 0 动画、0 重绘。
3. **图像**：Pillow 12.3.0；背景用“低分辨率色块 + BICUBIC 放大 + 轻微高斯模糊”生成，构建期预生成 6 张即可；文字 2× 渲染再 LANCZOS 缩小。
4. **字体**：随包只带 **ZCOOL KuaiLe（1.45 MB，OFL）** 作标题；需要正文再选 LXGW Marker Gothic 或猫啃珠圆体；一并附 `OFL.txt`。
5. **托盘**：`pystray` + `run_detached()`，菜单回调用 `root.after(0, …)`；通知用 `icon.notify()`。
6. **DPI/内存**：启动 `SetProcessDpiAwareness(2)`；隐藏覆盖层时释放大图；目标空闲内存 < 80 MB、CPU ≈ 0。
7. **合规**：随包附 Pillow(HPND)、pystray(LGPLv3)、字体(OFL) 许可证文本；不复制 GPL/NOASSERTION 项目代码。

## 被淘汰的候选及原因

- **PyGetWindow 0.0.9**：2020 年后停更，Windows 兼容性与多屏支持差。
- **PySide6 / PyQt5**：82 MB～500 MB 安装体积、冷启动慢；PyQt5 还是 GPL/商业双授权，与“小型常驻工具”目标冲突。
- **pywebview**：需要 WebView2 运行时与 pythonnet，内存高，且本项目不需要 CSS 动画。
- **customtkinter 6.0.0**：仅适合做问卷弹窗；新大版本稳定性未知，覆盖层仍用原生 tkinter。
- **windows-toasts / plyer**：额外依赖换不来实际收益，托盘气泡已够。
- **Meshy**：许可证 NOASSERTION，不能复用代码；只能看配色。
- **汉仪等商业字体**：不可免费再分发。
- **LXGW WenKai / Yozai**：质量很好但单字重 15–26 MB，对小工具过重（除非用户明确要手写风）。
- **ActivityWatch / Flowkeeper / Workrave / SelfControl 代码**：MPL/GPL 传染或平台不匹配，只借鉴交互，不复制实现。

## 专项：Tabbit（Chromium 分支）能否用 UIA 可靠读标签栏？

**结论：技术上可以，但没必要；窗口标题已是更稳、更便宜的主路径。**

- 自 Chromium 138（2025 年中）起，Windows 上**默认启用原生 UIA provider**，不再需要 `--force-renderer-accessibility`（Google 官方博客，2025-08-14）。Tabbit 若基于 ≥138，UIA 客户端可直接拿到浏览器 UI 与页面树；若是旧内核，或 fork 移除了无障碍，则 UIA 常常只返回顶层空壳。
- 旧内核下要读网页/标签栏，需以 `--force-renderer-accessibility` 启动（或由无障碍工具触发 accessibility mode）。`--force-renderer-accessibility` 主要保障**渲染进程**内容；标签栏属于浏览器 UI，在 accessibility mode 打开后才会暴露为 `TabItem`。MSAA/IA2 同样依赖浏览器进入无障碍模式，**不是“随便用 MSAA 就能读”**。
- 读“当前标签”而不是全部标签：定位 `ControlType.Tab`（标签栏），用 SelectionPattern 取当前选中项，或用 `SelectionItemPattern.IsSelected` 遍历 `TabItem`，`Name` 即标签标题（UIA 的 Name 通常是完整标题，不是 UI 上省略后的文本）。
- 代价与坑：跨进程 UIA 单次调用约几十毫秒，浏览器忙时可能阻塞数秒；必须在工作线程里做 COM 初始化（uiautomation 提供线程初始化辅助），不能放进 1 s 主循环；浏览器重启/换版本后控件树会变。**不建议**为“是否 TEDx”这一件事付出这些复杂度。
- 实操建议：先 `Tabbit Browser.exe --version` 或 `chrome://version` 确认内核；用 Windows SDK 的 Inspect.exe / Accessibility Insights 看标签栏是否有 `TabItem` 与名称。若标题已包含 TEDx，就直接用标题；只有在“标题被截断/需要知道非前台标签”时才落到 UIA，并把 UIA 轮询降到 5 s 级、失败即回退。
- 更可靠的替代（如以后要精确到 URL）：以 `--remote-debugging-port` 启浏览器走 CDP，或做浏览器扩展；两者都比 UIA 稳，但都需要改启动方式/装扩展，不适合当前“零侵入”目标。

---

## 追加定稿（2026-11-06 晚，覆盖本文“最终选型”第 2、3 条）

用户明确要求把全屏层改为 **HTML/CSS + Canvas 单文件跑在 WebView2 里**，用 **pywebview 承载**（约 200 行胶水），不再用 PySide6/QWebEngine。故实际选型为：

| 层 | 定稿 |
|---|---|
| 判定 | 可见窗口为主、进程为辅：`EnumWindows` + `IsWindowVisible` + `GetClassName(Chrome_WidgetWin_1)`；Toolhelp32 快照做进程预筛（排除 `--type=renderer` 子进程、多实例去重） |
| 全屏层（默认） | **pywebview 6.2.1 + pythonnet 3.2.1 + 系统 WebView2 Runtime 150.0.4078.83**，加载 `assets/guard-screen.html`（198 KB 自包含，字体内联）；无边框覆盖虚拟桌面、`SetWindowPos(HWND_TOPMOST)` 每秒重申、`ShowWindow` 隐藏/显示复用宿主 |
| 全屏层（兜底） | Pillow 11.3.0 预渲染静态图 + tkinter `overrideredirect` + `-topmost`（无 WebView2 时自动降级，功能不减） |
| 判定刷新 | 0.5 s 轮询（不是 50 ms 空转） |

实测资源：常驻 46.9 MB、空转 CPU 0.10%（2 个进程）；隐藏复用的 WebView2 宿主在“延长中”短暂存在，答完三问/去学习即释放。
本文第 2 节曾把 pywebview 标为“❌ 不划算”，该判断仅针对“用 HTML 渲染静态界面”的旧方案；改成动态 Canvas 界面并利用系统自带 WebView2 后，它是更优解（内存远小于 QtWebEngine，界面按原生分辨率重排）。
