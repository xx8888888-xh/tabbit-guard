<#
  TabbitGuard 开机自检（一次性执行，执行完即退出，不常驻、不占 CPU）

  目的：登录后回答三个问题——
    1) 守门员进程在不在，且是不是"本次开机"自己起来的；
    2) 它的控制通道能不能应答（进程活着不等于线程活着）；
    3) 计时线程在不在走（tick_age_ms 是心跳，不是墙钟）。

  设计约束：
    - 只读应用数据；唯一写入是自己的自检记录文件（logs/boot-selfcheck.jsonl 与 failures.log）
    - 不读取、不接触密码文件，不修改任何自启/配置/安全逻辑
    - 每次开机只留一条记录；失败时额外写一行到 failures.log，便于追溯"哪天开始没守住"
    - 退出码：0=通过，2=失败（写进计划任务/启动项历史即可看到）

  用法：
    powershell -NoProfile -ExecutionPolicy Bypass -File boot_selfcheck.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File boot_selfcheck.ps1 -Quiet -TimeoutSec 150
    登录钩子（启动文件夹快捷方式）：... -Quiet -StartDelaySec 60
#>
[CmdletBinding()]
param(
  [string]$DataDir = (Join-Path $env:APPDATA 'TabbitGuard'),
  [string]$ExpectedExe = '',
  [string]$ProcessName = 'TabbitGuard',
  [int]$TimeoutSec = 120,          # 等待守门员就绪的总时长（每 5 秒轮询一次）
  [int]$StartDelaySec = 0,         # 启动后先等这么多秒再开始查（登录钩子用它对齐"延迟 60 秒"）
  [int]$MaxGuardStartDelaySec = 300,  # 进程启动时间 - 开机时间 超过这个值，视为"不是开机自启"
  [int]$MaxTickAgeMs = 8000,       # 计时线程心跳超过这个值，视为卡住
  [switch]$Quiet
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

if ($StartDelaySec -gt 0) { Start-Sleep -Seconds $StartDelaySec }

$now      = Get-Date
$os       = Get-CimInstance Win32_OperatingSystem
$bootTime = $os.LastBootUpTime
$uptime   = [math]::Round(($now - $bootTime).TotalSeconds, 1)

$logsDir  = Join-Path $DataDir 'logs'
$jsonl    = Join-Path $logsDir 'boot-selfcheck.jsonl'
$failLog  = Join-Path $logsDir 'boot-selfcheck-failures.log'

# ---- 1) 自启登记（HKCU Run，程序自己写的那个值） ----
$runKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$regValue = $null
try {
  $regValue = (Get-ItemProperty -Path $runKeyPath -Name 'TabbitGuard' -ErrorAction SilentlyContinue).TabbitGuard
} catch { $regValue = $null }

# 从登记值里取出 exe 路径（形如 "C:\...\TabbitGuard.exe" --hidden）
$exe = $ExpectedExe
if (-not $exe -and $regValue) {
  if ($regValue -match '^\s*"([^"]+)"') { $exe = $matches[1] }
  elseif ($regValue -match '^\s*(\S+\.exe)') { $exe = $matches[1] }
}
if (-not $exe) { $exe = Join-Path $env:LOCALAPPDATA 'Programs\TabbitGuard\TabbitGuard.exe' }

$regOk = [bool]$regValue
$exeOk = Test-Path -LiteralPath $exe
$exeMtime = $null
if ($exeOk) { $exeMtime = (Get-Item -LiteralPath $exe).LastWriteTime }

# ---- 2) 控制通道查询（和 --probe 用的是同一条本机 TCP 通道） ----
function Get-GuardStatus {
  param([string]$InstanceFile, [int]$TimeoutMs = 1500)
  if (-not (Test-Path -LiteralPath $InstanceFile)) { return $null }
  $inst = $null
  try { $inst = Get-Content -LiteralPath $InstanceFile -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
  $port = 0
  if (-not [int]::TryParse([string]$inst.port, [ref]$port)) { return $null }
  if ($port -le 0 -or $port -gt 65535) { return $null }
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $iar = $client.BeginConnect('127.0.0.1', $port, $null, $null)
    if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $null }
    $client.EndConnect($iar)
    $stream = $client.GetStream()
    $stream.ReadTimeout = $TimeoutMs
    $payload = [System.Text.Encoding]::UTF8.GetBytes("{`"cmd`":`"status`"}" + "`n")
    $stream.Write($payload, 0, $payload.Length)
    $reader = New-Object System.IO.StreamReader($stream, [System.Text.Encoding]::UTF8)
    $line = $reader.ReadLine()
    if ([string]::IsNullOrWhiteSpace($line)) { return $null }
    return ($line | ConvertFrom-Json)
  } catch {
    return $null
  } finally {
    try { $client.Close() } catch {}
  }
}

function Get-GuardProcess {
  param([string]$ExePath, [string]$Name = 'TabbitGuard')
  $list = @(Get-Process -Name $Name -ErrorAction SilentlyContinue)
  if (-not $list.Count) { return $null }
  if ($ExePath) {
    $hit = $list | Where-Object { $_.Path -and ($_.Path -ieq $ExePath) } | Select-Object -First 1
    if ($hit) { return $hit }
  }
  return ($list | Select-Object -First 1)
}

# ---- 3) 轮询等待（登录后自启可能比自检慢几秒到几十秒） ----
$deadline = (Get-Date).AddSeconds([math]::Max(0, $TimeoutSec))
$proc = $null
$status = $null
while ($true) {
  $proc = Get-GuardProcess -ExePath $exe -Name $ProcessName
  if ($proc) {
    $status = Get-GuardStatus -InstanceFile (Join-Path $DataDir 'instance.json')
    if ($status) { break }
  }
  if ((Get-Date) -ge $deadline) { break }
  Start-Sleep -Seconds 5
  $proc = Get-GuardProcess -ExePath $exe -Name $ProcessName
}

# ---- 4) 旁证：日志/事件的最后时间 ----
function Get-LastLineTime {
  param([string]$Path, [string]$Kind)
  if (-not (Test-Path -LiteralPath $Path)) { return $null }
  try { $line = Get-Content -LiteralPath $Path -Tail 1 -Encoding UTF8 } catch { return $null }
  if ([string]::IsNullOrWhiteSpace($line)) { return $null }
  try {
    if ($Kind -eq 'log') {
      if ($line -match '^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}') {
        return [datetime]::ParseExact($matches[1], 'yyyy-MM-dd HH:mm:ss', $null)
      }
    } else {
      $obj = $line | ConvertFrom-Json
      if ($obj.ts) { return ([datetimeoffset]::Parse([string]$obj.ts)).LocalDateTime }
    }
  } catch {}
  try { return (Get-Item -LiteralPath $Path).LastWriteTime } catch { return $null }
}

$lastLogTime   = Get-LastLineTime -Path (Join-Path $logsDir 'guard.log') -Kind 'log'
$lastEventTime = Get-LastLineTime -Path (Join-Path $DataDir 'events.jsonl') -Kind 'event'

# ---- 5) 判定 ----
$reasons = New-Object System.Collections.Generic.List[string]
if (-not $regOk)    { $reasons.Add('REG_MISSING: HKCU Run 里没有 TabbitGuard 自启值（被清理/被 360 之类拦掉）') }
if (-not $exeOk)    { $reasons.Add("EXE_MISSING: 登记指向的 exe 不存在 -> $exe") }
if (-not $proc)     { $reasons.Add('PROC_DEAD: 自启登记在，但进程没起来') }
elseif (-not $status) { $reasons.Add('IPC_DEAD: 进程在，但控制通道无应答（可能卡在初始化或已失去响应）') }
else {
  if ($status.app -and ($status.app.running -eq $false)) {
    $reasons.Add('APP_STOPPING: 控制通道说 app.running=false（正在退出）')
  }
  if ($status.app -and ($null -ne $status.app.tick_age_ms) -and ([int]$status.app.tick_age_ms -gt $MaxTickAgeMs)) {
    $reasons.Add("TICK_STALE: 计时线程心跳 $($status.app.tick_age_ms)ms 超过 $MaxTickAgeMs ms，计时空转/卡住")
  }
}

$guardStart = $null
$startDelay = $null
$startErr = $null
if ($proc) {
  try {
    $guardStart = $proc.StartTime
    $startDelay = [math]::Round(($guardStart - $bootTime).TotalSeconds, 1)
    if ($startDelay -gt $MaxGuardStartDelaySec) {
      $reasons.Add("LATE_START: 进程启动比开机晚 $startDelay 秒，超过 $MaxGuardStartDelaySec 秒，不是随登录自启（多半是手动开的）")
    }
    if ($startDelay -lt -5) {
      $reasons.Add("CLOCK_SKEW: 进程启动时间早于开机时间 $startDelay 秒，时间基准不可信")
    }
  } catch {
    $startErr = "$($_.Exception.Message)"
    $reasons.Add("START_TIME_UNREADABLE: 读不到进程启动时间（$startErr），无法判断是否为开机自启")
  }
}

$result = if ($reasons.Count -eq 0) { 'OK' } else { 'FAIL' }

# ---- 6) 落盘（只追加自己的记录） ----
$record = [ordered]@{
  ts                = $now.ToString('o')
  boot_time         = $bootTime.ToString('o')
  uptime_sec        = $uptime
  result            = $result
  reasons           = @($reasons)
  reg_value         = [string]$regValue
  reg_ok            = $regOk
  exe_path          = $exe
  exe_exists        = $exeOk
  exe_mtime         = if ($exeMtime) { $exeMtime.ToString('o') } else { $null }
  guard_pid         = if ($proc) { $proc.Id } else { $null }
  guard_start       = if ($guardStart) { $guardStart.ToString('o') } else { $null }
  guard_start_delay = $startDelay
  guard_start_error = $startErr
  ipc_ok            = [bool]$status
  phase             = if ($status) { $status.machine.phase } else { $null }
  tick_age_ms       = if ($status) { $status.app.tick_age_ms } else { $null }
  session_seconds   = if ($status) { $status.machine.session_seconds } else { $null }
  next_interrupt_in = if ($status) { $status.machine.next_interrupt_in } else { $null }
  presence_detected = if ($status) { $status.presence.detected } else { $null }
  last_log_time     = if ($lastLogTime) { $lastLogTime.ToString('o') } else { $null }
  last_log_age_sec  = if ($lastLogTime) { [math]::Round(($now - $lastLogTime).TotalSeconds, 1) } else { $null }
  last_event_time   = if ($lastEventTime) { $lastEventTime.ToString('o') } else { $null }
  last_event_age_sec = if ($lastEventTime) { [math]::Round(($now - $lastEventTime).TotalSeconds, 1) } else { $null }
}

try {
  if (-not (Test-Path -LiteralPath $logsDir)) { New-Item -ItemType Directory -Path $logsDir -Force | Out-Null }
  Add-Content -LiteralPath $jsonl -Value ($record | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
  if ($result -ne 'OK') {
    Add-Content -LiteralPath $failLog -Encoding UTF8 -Value (
      '{0} FAIL boot={1} pid={2} delay={3}s reasons={4}' -f `
        $now.ToString('yyyy-MM-dd HH:mm:ss'), $bootTime.ToString('yyyy-MM-dd HH:mm:ss'),
        ($(if ($proc) { $proc.Id } else { '-' })), ($(if ($null -ne $startDelay) { $startDelay } else { '-' })),
        ($reasons -join ' | '))
  }
} catch {
  if (-not $Quiet) { Write-Host "写自检记录失败：$($_.Exception.Message)" }
}

# ---- 7) 人话输出 ----
if (-not $Quiet) {
  Write-Host ('TabbitGuard 开机自检  {0}' -f $now.ToString('yyyy-MM-dd HH:mm:ss'))
  Write-Host ('  本次开机      : {0}（已运行 {1} 分钟）' -f $bootTime.ToString('yyyy-MM-dd HH:mm:ss'), [math]::Round($uptime / 60, 1))
  Write-Host ('  自启登记      : {0}' -f ($(if ($regOk) { '存在' } else { '缺失' }) + '  ' + [string]$regValue))
  Write-Host ('  登记的 exe    : {0}' -f ($(if ($exeOk) { '存在' } else { '不存在' }) + '  ' + $exe))
  if ($proc) {
    Write-Host ('  守门员进程    : PID {0}，启动于 {1}，比开机晚 {2} 秒' -f $proc.Id, `
      $(if ($guardStart) { $guardStart.ToString('HH:mm:ss') } else { '未知' }), `
      $(if ($null -ne $startDelay) { $startDelay } else { '未知' }))
  } else {
    Write-Host '  守门员进程    : 未运行'
  }
  if ($status) {
    Write-Host ('  控制通道      : 在线，心跳 {0} ms，阶段 {1}，本次已累计 {2} 秒，距下次打断 {3}' -f `
      $status.app.tick_age_ms, $status.machine.phase, $status.machine.session_seconds, $status.machine.next_interrupt_in)
  } else {
    Write-Host '  控制通道      : 无应答'
  }
  Write-Host ('  guard.log 末条: {0}' -f ($(if ($lastLogTime) { $lastLogTime.ToString('yyyy-MM-dd HH:mm:ss') } else { '无' })))
  Write-Host ('  最近一条事件  : {0}' -f ($(if ($lastEventTime) { $lastEventTime.ToString('yyyy-MM-dd HH:mm:ss') } else { '无' })))
  if ($result -eq 'OK') {
    Write-Host '  结论          : 通过 —— 本次开机守门员已起来且计时在走'
  } else {
    Write-Host '  结论          : 失败'
    foreach ($r in $reasons) { Write-Host ("    - " + $r) }
    Write-Host ("  已写入        : " + $failLog)
  }
}

if ($result -eq 'OK') { exit 0 } else { exit 2 }
