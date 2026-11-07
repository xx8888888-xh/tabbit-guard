# 密码门禁设计稿（v1）

- 状态：**已按你的裁定落地**（A–F 照改，C 改为授权票据模型、F 补 Shift 降级路，见第 9 节）。
- 本文不出现真实密码；全文只用「8 位数字」描述已设置的值，测试一律用假密码（代码内由三段拼接，任何文件都不出现连续明文字节）。
- 设计口径以你本次给定的 1/2/3 条为准；本文只补充「接到现有代码的哪个位置」与「怎么证明」。

---

## 0. 一句话方案

**入口包装层负责「先验后拉」，进程层只在守门员已经运行时做保守兜底。**
密码只以 `PBKDF2-HMAC-SHA256(密码, 16 字节随机 salt, 210000 次)` 的摘要 + salt + 迭代次数 + 版本号存在进程内，
落盘前整段 JSON 用 **Windows DPAPI（当前用户范围）** 包成不透明二进制，存到
`%LOCALAPPDATA%\TabbitGuard\gate.dat`。校验只在入口进程内做，不写任何明文/临时文件，不把密码通过 IPC 传给守门员。
连错 5 次冷却 30 秒；取消/Esc 直接放弃，浏览器进程数为 0。

---

## 1. 拦在哪一层

### 1.1 强制层：启动入口包装（唯一能保证「验证通过才拉起」的一层）

所有「打开 Tabbit」的入口统一指向同一个参数：

| 入口 | 目标 |
|---|---|
| 桌面快捷方式 / 开始菜单 / 任务栏 | `TabbitGuard.exe --launch-browser` |
| `run_guard.bat`（分发目录） | `start "" "TabbitGuard.exe" --launch-browser` |
| `TabbitGuard.exe` 双击（无参数） | 等同 `--launch-browser`（已批准，见 9-E） |
| 开机自启 / 托盘驻留 | `TabbitGuard.exe --hidden`（**不弹密码**，因为这不是「打开浏览器」） |

入口进程的执行顺序（**注意：密码校验在 `CreateProcess(浏览器)` 之前**）：

```
点击入口（无参数 = --launch-browser；自启/托盘用 --hidden，不弹密码）
  ├─ 检测到 Tabbit 已有可见窗口？
  │     └─ 是 → 把已有窗口置前，直接结束（门禁只挡“新打开”，不反复问）
  └─ 否
       ├─ gate.dat 不存在 / DPAPI 解不开 → 首次设置（输入两次，掩码）
       ├─ 弹出密码窗（掩码、置顶、抢焦点）
       ├─ 进程内 PBKDF2 校验
       │     ├─ 错 → “再试一次”（不显示剩余次数），清空输入，留在密码窗
       │     ├─ 连错 5 次 → 冷却 30 秒（输入禁用，不显示剩余次数）
       │     └─ 取消 / Esc / 关闭 / 空闲超时 → 销毁窗口，退出码 0，什么都不拉起
       └─ 对
            ├─ 按住 Shift 启动（降级路）→ 直接拉起浏览器，**不启动守门员**；这条同样验密码
            └─ 默认路径：确保守门员已就绪：已运行则复用；未运行则先启动 `--hidden`
                  └─ 守门员起不来 → 不拉起浏览器，弹明确可操作的提示并退出（fail-closed）
            ├─ 通过 IPC 告诉守门员“本次启动已授权”（只传路径 + TTL，不传密码）
            ├─ `CreateProcess(浏览器 exe)` 拉起 TabbitBrowser
            └─ 入口进程退出（不留半截进程）
```

**降级路（按住 Shift）** 是守门员不可用时的唯一出路：只做密码校验，然后直接拉起浏览器；
不启动守门员、不发 `auth_unlock`。它**没有**跳过密码，不是无密码后门。触发方式同时写进
`使用说明.txt`。

**为什么这一层不会误杀浏览器子进程：** 它根本不扫描、不枚举、不终止任何进程。
它只做两件事：在密码通过后 `CreateProcess` 一个浏览器根进程；把「本次启动已授权」告诉守门员。
浏览器的 renderer/gpu/utility 子进程、更新程序、崩溃恢复都不经过这个入口进程，因此碰不到它们。

### 1.2 兜底层：授权票据模型（只在守门员运行时生效，**永不杀进程**）

> **定位（已批准）**：**入口层是强制层，进程层是补漏层；任何判断不确定时默认放行。**

用途：覆盖「用户绕过快捷方式，直接双击浏览器 exe」。实现用**现有 `guard.detect.sample_processes()`
的 200ms 快照差分**，不用 WMI `Win32_ProcessStartTrace`：后者在普通用户权限下可能 Access Denied，
还要 COM 线程；快照差分已经在 `detect.py` 里验证过、无需管理员、退出干净。差分只处理
「守门员启动之后新出现」的 PID。

**授权票据**（只在内存，不落盘）：

```
授权 = 校验成功时写入 (时间戳, 浏览器 exe 规范化路径, 有效期 120s)，进程退出即消失。
```

只有**同时满足**下面四条，才把新根进程标记为“被授权启动”（记 `gate_ticket_ok`）：

1. 出现新根进程（父进程不在同类进程组里）；
2. 其 image path 与授权路径**完全一致**（`normcase(abspath)`）；
3. 在有效期内（单调时钟）；
4. 父链不含 `--type=`、更新器、崩溃上报（`updater/setup/install/crashpad/werfault`）。

**不满足这四条的一律放行**（记 `gate_bypass_seen{reason}` 供事后查看），
**不做任何杀进程动作**。宁可漏杀，也不误杀慢启动的浏览器。

| 情形 | 动作 |
|---|---|
| 新根进程 + 票据四条件全满足 | 放行 + 记 `gate_ticket_ok`，票据置为已用 |
| 新根进程，但票据缺失/过期/路径不符 | **放行** + 记 `gate_bypass_seen{reason}` |
| 子进程（父进程已在同类组里） | 放行，不计事件 |
| 更新器 / 崩溃上报 / 父链命中 `--type=` | 放行 |
| 守门员启动时就存在的进程 | 放行（启动快照登记为“祖父进程”，重启守门员不打扰正在用的浏览器） |
| 任何拿不准的情况 | **放行**（本层没有终止进程的代码路径） |

这一层**不是**强制层：它能记录“有人绕过了入口”，但不会因此杀掉浏览器，也不会让浏览器崩掉。

### 1.3 为什么不选其它层

| 方案 | 问题 |
|---|---|
| 计划任务 | 只能覆盖“计划任务自己”的触发；用户双击 exe/快捷方式仍绕过；仍然要入口包装 |
| IFEO（Image File Execution Options）劫持 | 全局劫持 `Tabbit Browser.exe`，**子进程/更新程序也会被卷进去**，正是你说的“一打开就崩”；不做 |
| 文件 ACL / 改浏览器文件名 | 破坏浏览器自身更新与崩溃恢复；不做 |
| 内核驱动 / 进程创建回调 | 需要签名驱动/管理员，分发成本与风险都过高；不做 |

### 1.4 诚实边界（软锁，不是系统级策略）

- 守门员**没在运行**时，用户直接双击 `Tabbit Browser.exe`：这一层拦不住。文档必须写清楚。
- 守门员在运行、但用户绕过入口直开浏览器：进程层只记 `gate_bypass_seen`，**不杀进程**（按
  本次批准的口径：宁可漏杀）。
- 守门员起不来时默认 fail-closed（不打开浏览器），同时提供 Shift 降级路（仍需密码）。
- 这是「防手滑/防自己」的软锁，不是防止有心人绕过的安全产品。README 会写这句。

### 1.5 不许变成新的打断

- 现有 `app.py` 里已经有一个 `gate_open`，它表示**退出三问窗口**，不是密码门禁；本次不改它的语义。
- 密码窗跑在**入口进程**里（`--launch-browser` 的那一下），不在守门员进程里，所以守门员的计时/打断
  完全不会被密码窗挡住；`status()["auth"]` 只暴露票据状态，不暴露任何密码材料。
- 密码窗只在「入口点击」时出现；**打断界面展示期间、托盘驻留期间、开机自启期间都不弹密码**。
- 一次校验、本次启动有效：入口验证通过后通过 IPC 写票据 `(mono_now, exe 路径, TTL 120s)`；守门员据此标记
  本次根进程；子进程按父链放行；浏览器已有可见窗口时入口直接置前，不再问。
- 密码窗用 Tk（冷启动毫秒级），不用 WebView2（现有覆盖层冷启动 8–13s，会变成新的等待/打断）。

---

## 2. 密码摘要存在哪、怎么用 DPAPI 包裹

### 2.1 位置

```
%LOCALAPPDATA%\TabbitGuard\gate.dat     ← 只有 DPAPI 密文，没有明文、没有可读 JSON
```

- **不**放 `%APPDATA%\TabbitGuard\`（那是事件/日志/诊断包的数据目录，避免被诊断包带走）。
- **不**放 `dist\TabbitGuard\`、**不**放 exe 同级、**不**写进 `config.json`。
- 测试用 `TABBIT_GUARD_GATE` 环境变量指向临时目录；测试永远不会碰真实 `gate.dat`。

### 2.2 进程内的明文结构（只存在于内存，DPAPI 之前）

```json
{
  "v": 1,
  "alg": "pbkdf2_hmac_sha256",
  "iter": 210000,
  "salt_hex": "<16 字节 = 32 个十六进制字符>",
  "hash_hex": "<32 字节派生密钥 = 64 个十六进制字符>"
}
```

- salt：`secrets.token_bytes(16)`，每次首次设置重新生成。
- 派生：`hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 210000, dklen=32)`。
- 比较：`hmac.compare_digest(派生, 存储的 hash)`。
- 版本号 `v=1` 固定算法参数；将来换算法只升 `v`，旧文件按旧参数校验或要求重设。
- 只存这四项 + 算法名；**不存明文、不存 Base64 明文、不做可逆加密**。

### 2.3 DPAPI 包裹

- `CryptProtectData`（`crypt32.dll`）：
  - **不加** `CRYPTPROTECT_LOCAL_MACHINE` → 当前用户范围；
  - 加 `CRYPTPROTECT_UI_FORBIDDEN` → 不弹系统授权框；
  - 可选 entropy `b"TabbitGuard/PasswordGate/v1"` → 再绑一层应用标识。
- 整个 JSON 序列化成字节 → DPAPI 密文 → 直接写成 `gate.dat`。文件本身没有 magic/header 明文，打开是二进制。
- 写入用「密文临时文件 + `os.replace` 原子替换」：临时文件里也只有 DPAPI 密文，**没有明文**；失败即删除。
- 写完执行：

  ```
  icacls "<gate.dat>" /inheritance:r /grant:r "%USERNAME%":F
  ```

- **首次写入后必须校验 ACL 是否真的生效**：用 `win32security` 读 DACL，要求「只有当前用户 1 条
  `ACCESS_ALLOWED`、完全控制 `FILE_ALL_ACCESS`、没有继承 ACE」。结果写进 `events.jsonl` 的
  `gate_store{acl_ok}`；若不生效再写一条 `gate_store_acl_failed` 并保留原始 icacls 输出摘要
  （不含密码）。DPAPI 仍是主保护，ACL 是第二道门。
- 校验时：读 `gate.dat` → `CryptUnprotectData` → 得到 JSON → 进程内 PBKDF2 比较。**全程不写盘、不写临时文件、不走 IPC**。

### 2.4 换用户 / 换机器时的表现

- DPAPI 当前用户密钥解不开 → `CryptUnprotectData` 失败。
- 处理：**视为“未设置”**，走首次设置流程（让当前用户重新设一个密码），而不是把用户锁死。
- 记一条 `gate_store_unreadable`（只记原因，如 `dpapi_failed`，不含任何密文/明文）。
- 诚实说明：这意味着把 `gate.dat` 拷到另一台机器/另一个用户下，门禁会重置为“未设置”。
  这符合你说的“换用户或换机器都解不开”，也不会造成无法使用。

### 2.5 忘记密码

- 关掉程序 → 删除 `%LOCALAPPDATA%\TabbitGuard\gate.dat` → 下次点入口走首次设置。
- 文档只写这个本地重置方法，**不写任何真实密码**。

### 2.6 禁止项与落实方式

| 禁止 | 落实方式 |
|---|---|
| 明文 / Base64 明文 / 可逆加密 | 代码只允许 `pbkdf2_hmac` + `compare_digest`；review + 单测断言 `gate.dat` 里解不出明文 |
| 放 exe 同级 `.txt` | 只写 `%LOCALAPPDATA%\TabbitGuard\gate.dat`；不写任何 `.txt` |
| 写进 `config.json` | `Config` 只新增 `browser_exe`（路径），不新增任何密码字段 |
| 出现在 `guard.log` / `events.jsonl` | 事件只记 `gate_ok/gate_fail/gate_cooldown/gate_cancel` 的计数/原因，**不记输入、salt、hash** |
| 出现在诊断 zip | `diagnostics.py` 只读 `%APPDATA%\TabbitGuard`；`gate.dat` 在 `%LOCALAPPDATA%`，且导出时显式拒绝 `gate.dat` |
| 出现在截图 | 密码框 `show="*"`；诊断截图不抓密码窗；验收对 PNG 做字节检索 |
| 出现在测试固定值 | 测试只用假密码（三段拼接，不构成连续明文）；真实 `gate.dat` 不进测试目录 |
| 校验写临时文件 | 校验路径只读 `gate.dat` + 内存 PBKDF2；唯一临时文件是写入时的 **DPAPI 密文**，不是明文 |
| 输入框非掩码 | Tk `Entry(show="*")`；首次设置的两个框同样掩码 |
| 记忆上次密码 | 不存 last/autofill；每次打开都空框；校验后 `delete(0, END)` 并 `del` 局部变量 |
| 密码通过 IPC | IPC 只传 `{"cmd":"auth_unlock","ttl":120}`，不传任何密码/摘要 |

补充一个诚实说明：Python 字符串无法像 C 那样可靠地清零内存；密码只存在于密码框和一次局部变量中，
入口进程在校验后立即退出，暴露窗口尽量短。这是语言层面的限制，不写进报告当“绝对安全”承诺。

---

## 3. 输错、冷却、取消三条路径的状态机

```
[U] 未配置 ──点入口──> [S] 首次设置（两次输入，掩码）
                         ├─ 两次一致 ──> 写 gate.dat ──> [L] 已解锁
                         └─ 取消/Esc ──> [X] 放弃（0 进程）

[P] 密码窗 ──输入+回车──> [C] 校验中（进程内 PBKDF2，输入禁用）
   ├─ 正确 ──> [L] 已解锁 ──> 确保守门员就绪 ──> 拉起浏览器 ──> [D] 完成（入口进程退出）
   ├─ 错误 ──> [W] “再试一次”（清空输入，回到 [P]；不显示剩余次数）
   │           └─ 连续第 5 次 ──> [K] 冷却 30s
   └─ 取消 / Esc / 关闭 / 空闲 60s ──> [X] 放弃

[K] 冷却 ──单调时钟 30s──> [P]（失败计数归零；不显示剩余次数；取消仍可用）
[L] 已解锁 ──本次启动有效──> 不再询问；子进程按父链放行
```

| 状态 | 界面 | 输入 | 落盘事件 | 浏览器进程数 |
|---|---|---|---|---|
| `P` 密码窗 | 奶油底 + 珊瑚按钮 + `show="*"` | 可用 | 无 | 0 |
| `C` 校验中 | 输入禁用，短“正在确认…” | 不可用 | 无 | 0 |
| `W` 再试一次 | 只显示“再试一次” | 可用 | `gate_fail{count}`（无输入内容） | 0 |
| `K` 冷却 | 输入禁用，只显示“请稍后再试” | 不可用（取消可用） | `gate_cooldown{seconds=30}` | 0 |
| `X` 取消 | 窗口销毁 | — | `gate_cancel{reason=cancel\|esc\|close\|idle_timeout}` | 0（且 5 秒后仍为 0） |
| `L` 已解锁 | 窗口销毁 | — | `gate_ok{duration_ms}` | ≥1（根进程） |
| `D` 完成 | 入口进程退出 | — | `gate_launch{exe}` | ≥1，且有可见窗口 |

边界：

- 浏览器已有可见窗口 → 入口直接置前，**不进入 P**（门禁只挡“新打开”）。
- 守门员已在运行 → 复用，不重复启动；入口只发 `auth_unlock`。
- 守门员起不来 → 默认**不拉起浏览器**（fail-closed），关闭密码窗后弹一个**明确可操作**的错误框：
  可以「先在托盘启动守门员再点一次」，或「按住 Shift 再点入口走降级路」。**不是静默失败。**
  退出码 3，`events.jsonl` 记 `gate_guard_unavailable{reason}`。
- 降级路（按住 Shift）：验密码通过 → 直接拉起浏览器；**不启动守门员**，退出码 0。
  错密码/取消 → 与正常路径一样 0 进程。
- 浏览器 exe 找不到 → 在密码窗前弹一次文件选择（存 `config.json` 的 `browser_exe`，不是密码）；
  取消选择 → `gate_cancel{reason=no_browser_exe}`，0 进程。
- 冷却期按 Esc/取消：允许，直接 `X`，不启动任何东西。
- 空闲 60s：`X`（生产默认 60；验收可用环境变量缩短，见 5.2）。

---

## 4. 怎么证明「文件里没有明文」

### 4.1 专用检索工具（落地时新增）

`tools/scan_secrets.py`：

- 密码**只从 stdin 读**（`input()` / `sys.stdin.readline()`），**不接受命令行参数、不读环境变量、不读剪贴板、不回显、不写任何文件**。
- 扫描范围：
  - 仓库（排除 `.venv/`、`.git/`），包含 `dist/TabbitGuard/`、`docs/`、测试、日志样本；
  - `%APPDATA%\TabbitGuard\`（`guard.log`、`events.jsonl`、`quiz/`、`state.json`、`config.json`）；
  - `%LOCALAPPDATA%\TabbitGuard\gate.dat`（按原始字节扫描）；
  - `docs/*.png`（按原始字节扫描）；
  - 诊断 zip（`zipfile` 逐成员读入内存扫描）。
- 同时按 UTF-8、ASCII、UTF-16LE 三种编码匹配；命中只打印**文件路径和偏移**，绝不打印密码本身。
- 退出码：0 命中 = 0；有命中 = 1。

### 4.2 实际检索命令（落地后照这个跑）

```powershell
# 在项目根目录；密码在提示符里输入，只进内存
.\.venv\Scripts\python.exe tools\scan_secrets.py `
  --root . `
  --data-dir "$env:APPDATA\TabbitGuard" `
  --gate-dir "$env:LOCALAPPDATA\TabbitGuard" `
  --zip "docs\diagnostics-sample.zip"
```

预期输出（必须一字不差地看到 0）：

```
扫描 N 个文件（含 zip 内 M 个成员），命中 0
```

命中 0 即证明：源码、测试、README、文档、日志、events、诊断 zip、gate.dat、PNG 里都没有明文。

### 4.3 交叉验证（不依赖我们的工具）

文本文件（PowerShell，密码只在内存）：

```powershell
$p = Read-Host "输入密码（仅本次内存使用）"
Get-ChildItem -Path . -Recurse -File |
  Where-Object { $_.FullName -notmatch '\\.venv\\|\\.git\\' } |
  Select-String -SimpleMatch -Pattern $p -List
```

预期：**无任何输出**（0 文件命中）。

`gate.dat` 是 DPAPI 密文，另用 Python 断言它不含可读字符串：

```powershell
.\.venv\Scripts\python.exe -c @"
import pathlib, sys
b = pathlib.Path(sys.argv[1]).read_bytes()
print('bytes=', len(b))
print('ascii_runs>=8=', sum(1 for i in range(len(b)-7) if all(32 <= b[i+k] < 127 for k in range(8))))
"@ "$env:LOCALAPPDATA\TabbitGuard\gate.dat"
```

预期：`ascii_runs>=8= 0`（DPAPI 密文里没有 8 个连续可读 ASCII 字符，更不会有 8 位数字）。

### 4.4 证据清单

| 位置 | 检索方式 | 预期 |
|---|---|---|
| 源码 / 测试 / README / 文档 | `scan_secrets.py` + `Select-String` | 0 命中 |
| `guard.log` | `scan_secrets.py --data-dir` | 0 命中 |
| `events.jsonl` | 同上 | 0 命中 |
| `docs/*.png`（含密码窗截图） | 字节扫描 | 0 命中；截图里只有 `*` |
| 诊断 zip（含 zip 内成员） | `scan_secrets.py --zip` | 0 命中；成员清单里没有 `gate.dat` |
| `gate.dat` | 字节扫描 + ASCII 连续串 | 0；只有 DPAPI 密文 |
| git 提交 | 提交前跑一次 `scan_secrets.py` | 0 命中才提交 |
| 测试固定值 | `scan_secrets.py` 从 stdin 读密码全文检索 | 0 命中（固定值由三段拼接，不构成连续明文） |

---

## 5. 怎么证明「验证通过才拉起、否则一个浏览器进程都没有」

### 5.1 计数口径

用项目已有的 `guard.detect.sample_processes()`，不引入新依赖：

```python
def browser_procs(cfg):
    names = {normalize_process_name(n) for n in cfg.process_names}
    return [p for p in sample_processes() if normalize_process_name(p.name) in names]
```

根进程数 = 父进程不在同组内的那些（与 `detect.evaluate` 的 `roots` 口径一致）。
窗口数 = `sample_windows()` 里属于这些 PID 的可见窗口（优先 `Chrome_WidgetWin_1`；
替身浏览器没有这个类名时按 `detect.evaluate` 的既有回退口径统计）。

### 5.2 入口路径 × 输入 × 进程数

前置：为了让「前后 0」可断言，同时不碰用户正在用的真实浏览器，验收用一个**替身浏览器**：
把 `tools/fake_browser.py` 用 PyInstaller 打成 `TabbitFake.exe`（进程名 `TabbitFake`），
把测试配置的 `process_names` 设为 `tabbitfake`、`browser_exe` 指向这个替身。
进程计数**按 exe 绝对路径过滤**，因此真实 Tabbit 在跑也不影响断言。
替身支持 `--delay N`（先睡 N 秒再建窗口，用来证明慢启动不被误杀）。

| # | 入口 | 输入 | 浏览器进程数（前 → 后） | 其他断言 |
|---|---|---|---|---|
| N1 | 首次设置 | 两次不一致 | 0 → 0 | 只有“两次不一致，再试一次”；不写 gate.dat |
| N2 | 首次设置 | 两次一致 | 0 → ≥1 | 写 gate.dat；`acl_check` 仅当前用户；文件无明文；守门员就绪 |
| N3 | — | — | — | `scan_secrets.py`（密码从 stdin）：仓库/日志/gate.dat/zip 命中 0 |
| N4 | 快捷方式 | 错 1 次 | 0 → 0 | 文案只有“再试一次”；5 秒后仍 0；Esc 后仍 0 |
| N5 | 同上 | 连错 5 次 | 0 → 0 | 第 5 次后冷却 `remaining≥29`；输入禁用；无剩余次数 |
| N6 | 同上 | 冷却中取消 | 0 → 0 | 入口退出；5 秒后仍 0 |
| N7 | 同上 | 正确 + 替身慢启动 3s | 0 → ≥1 根进程 | 进程出现到窗口 ≥2s；5 秒后仍活着且有窗口；`phase=counting` |
| N8 | 同上（浏览器已开） | 再次点击 | 不新增根进程 | 直接置前；不弹密码窗 |
| N9 | 同上 | 空闲超时 | 0 → 0 | `gate_cancel{reason=idle_timeout}`；生产 60s，验收缩短 |
| N10 | 同上 | 取消按钮 | 0 → 0 | 5 秒后仍 0 |
| N11 | 入口 + 按住 Shift（验收取 `TABBIT_GUARD_FORCE_DEGRADE`） | 错/对 | 0 → 0 / 0 → ≥1 | 降级路同样验密码；正确后浏览器起、**守门员进程 0** |
| N12 | 直接双击替身 exe（守门员在跑） | 不输入 | 新根进程保持 | 只记 `gate_bypass_seen`，**进程不被杀**（宁可漏杀） |

速度约定：`TABBIT_GUARD_AUTH_IDLE` / `TABBIT_GUARD_AUTH_COOLDOWN` 只给验收缩短等待；
生产默认 60s / 30s 由 `auth_state.py` 常量保证，单测用注入的单调时钟验证 30 秒整。

### 5.3 断言写法

- 错误/取消：`_wait` 2 秒后 `assert len(browser_procs(cfg)) == 0`；再等 5 秒复查仍为 0；
  `assert` 没有 `--launch-browser` 入口进程残留；守门员进程数为 0（密码没通过就不该起守门员）。
- 正确：`_wait` 最多 45 秒，`assert len(browser_procs(cfg)) >= 1`；
  再等 `_wait` 可见窗口 `>=1`；`status()` 里 `presence.detected/counts == True`、`machine.phase == "counting"`。
- 慢启动：替身 `--delay 3`；记录「进程首次出现 → 可见窗口出现」的间隔，`assert >= 2.0s`；
  再过 5 秒复查进程与窗口都还在（没有被误杀）。
- 直开浏览器：守门员在跑时直接启动替身 exe，`assert` 进程仍活着、`events.jsonl` 出现
  `gate_bypass_seen`；**不写“杀进程”断言**（本层没有这个行为）。
- 全程同时记 `events.jsonl` 的 `gate_*` 事件，但**断言进程数与窗口数，不断言日志字符串**（除 N9/N12 的事件类型）。

### 5.4 验收脚本落点

`tools/acceptance.py` 新增场景 N（12 步），复用现有 `Row/_wait/_step/_print_table`；
单测放 `tests/test_gate_store.py`（PBKDF2/DPAPI/损坏/ACL）与 `tests/test_gate_state.py`（状态机纯逻辑）。
全量 85 步回归**放在门禁落地之后一起跑**（按你的要求，现在不单独跑）。

---

## 6. 接到现有代码的改动面（落地时）

| 文件 | 改动 |
|---|---|
| `guard/gate_store.py`（新） | PBKDF2 + DPAPI 读写 `gate.dat`；`load/save/verify`；不碰日志 |
| `guard/gate_ui.py`（新） | Tk 密码窗/首次设置；`show="*"`；沿用 `guard.ui.theme` 的 CREAM/CORAL/字体/圆角；Esc/关闭/空闲取消 |
| `guard/launcher.py`（新） | 浏览器 exe 发现（运行中进程 → App Paths 注册表 → 常见目录 → 文件选择）、`CreateProcess`、失败提示 |
| `guard/gate_flow.py`（新） | 入口编排：置前 → 密码窗 → 确保守门员 / Shift 降级 → `auth_unlock` → 拉起浏览器 |
| `guard/auth_state.py`（新） | 冷却/空闲纯逻辑（单调时钟）；`shift_held()`（含验收覆盖开关） |
| `guard/procwatch.py`（新，补漏层） | 200ms 快照差分、授权票据、父链/更新器判定；**只记事件，永不杀进程** |
| `run.py` | 新增 `--launch-browser` / `--degrade`；无参数等同 `--launch-browser`；`--hidden` 保持自启 |
| `guard/app.py` | IPC `auth_unlock` 写内存票据；`status()["auth"]`；tick 里调 `procwatch.observe`（不改 `gate_open`） |
| `guard/paths.py` | `gate_path()` 用 `%LOCALAPPDATA%`；测试覆盖 `TABBIT_GUARD_GATE` |
| `guard/config.py` | 仅新增 `browser_exe`（路径）；**不新增任何密码字段** |
| `guard/diagnostics.py` | 显式拒绝 `gate.dat`；导出内容不含密码（本来就没有） |
| `guard/ipc.py` | `ControlServer` 支持自定义端口段/实例文件名；`send_command_file`（验收控制密码窗用） |
| `tools/build_dist.py` | `run_guard.bat` 改 `--launch-browser`；`使用说明.txt` 更新入口/重置说明 |
| `tools/scan_secrets.py`（新） | 第 4 节的检索工具 |
| `tools/acceptance.py` | 场景 N；进程数/窗口数断言 |
| `tests/test_gate_store.py`、`tests/test_gate_state.py`（新） | 假密码（三段拼接）；临时 `TABBIT_GUARD_GATE` |
| `README.md` / `DECISIONS.md` | 软锁说明、首次设置、忘记密码重置；门禁属用户明确要求，记录在授权清单 |

---

## 7. 测试与验收计划（落地后）

### 7.1 单测（不碰真实密码）

1. `salt` 长度 16；`iter=210000`；`hash` 长度 32。
2. 假密码正确/错误各一次；`compare_digest` 行为。
3. DPAPI 往返：写 `gate.dat` → 读回 → 验对；`gate.dat` 字节里搜不到假密码、`pbkdf2`、`salt` 明文。
4. 损坏/截断 `gate.dat` → `load()` 返回未配置，不抛异常。
5. 换 entropy/换用户模拟 → 解密失败 → 未配置。
6. 冷却状态机：5 次失败 → 30 秒（用注入单调时钟，不真等）；冷却后计数归零。
7. 取消/Esc/空闲：状态回 `X`，不调用 launch。
8. `config.json` 里没有密码字段（结构断言）。

### 7.2 验收（场景 N）

- 错 1 次 / 连错 5 次 / 冷却 Esc / 取消 / 空闲 / 正确 / 浏览器已开 / 直接 exe 兜底 / 子进程与更新器夹具。
- 每步记「进程数前 → 后」「窗口数」「密码窗是否出现」「事件类型」。
- 正确密码那一行再跑一次真实浏览器 smoke（可见窗口类名）。
- 诊断 zip 导出后用 `scan_secrets.py --zip` 断言 0 命中。

### 7.3 效率与顺序

- 源码跑通单测 + 场景 N 后再冻一次 exe；冻完只跑场景 N + 关键几条，不重复全套。
- 全量 85 步回归在门禁落地后**一次性**补跑（时钟改动 + 门禁一起）。
- 报告开头写时间账：本轮耗时、冻了几次 exe、耗时主项。

---

## 8. 本地 git init（不建远端）

```powershell
cd C:\Users\xx\Documents\Trae-CN\temp_20261106_05\tedx-guard
git init
# .gitignore 至少包含：
#   dist/
#   .venv/
#   __pycache__/
#   .pytest_cache/
#   build/
#   TabbitGuard.exe
#   gate.dat
git add guard tests tools assets docs run.py run_guard.bat run_console.bat `
        README.md DECISIONS.md requirements.txt .gitignore
git commit -m "chore: 本地留档（时间压缩剧本 + 时钟跳变 + 文档）"
git remote -v   # 预期为空，不建远端
```

- 提交前跑一次 `scan_secrets.py`，0 命中才提交。
- `dist/` 按你的要求排除；断电后靠源码 + 文档重建，不靠二进制。
- 密码门禁落地后再做第二次小步提交，提交说明同样不写任何密码。

---

## 9. 需要你过稿时拍板的点

| # | 决定 | 我的建议 | 备注 |
|---|---|---|---|
| A | `gate.dat` 放 `%LOCALAPPDATA%\TabbitGuard\` | **已批准** | 与 `%APPDATA%` 数据目录分离，诊断包天然不包含 |
| B | 迭代次数 210000 | **已批准** | 满足你给的 ≥200000；比 200000 略高 |
| C | 进程层兜底是否做 | **做，但改成授权票据模型** | 已按你的口径：四条全满足才记为“授权”；不满足一律放行；**永不杀进程**；入口层是强制层，进程层是补漏层 |
| D | 连错 5 次 / 冷却 30s / 空闲 60s | **已批准** | 冷却只用单调时钟（不用墙钟） |
| E | `TabbitGuard.exe` 无参数 = `--launch-browser` | **已批准** | 双击 exe 也走门禁；`--hidden` 专用于自启/托盘 |
| F | 守门员起不来时 fail-closed | **已批准，并补 Shift 降级路** | 默认不打开浏览器 + 明确可操作提示；Shift 降级路同样验密码，不启动守门员 |
| G | 首次设置输入两次，不另设“确认密码”第三步 | 是 | 两次一致即写入并解锁 |
| H | `gate.dat` 解不开（换机/换用户）→ 视为未设置 | 是 | 不锁死；重新设置 |
| I | 现在先做本地 git init + 首次提交 | 已完成 | 不含密码、不建远端 |

以上 A–F 已按你的裁定落地（C 改为授权票据、F 补 Shift 降级路）；G–I 保持原样。
落地时真实密码只在本地密码窗里输入一次，不写进任何文件、提交说明、报告；报告只写「已设置为 8 位数字」。
