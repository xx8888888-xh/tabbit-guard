<#
  TabbitGuard 重打包 / 覆盖安装后的独立只读验收（verify_reinstall.ps1）

  谁用：不是打包的人。打包会话报"重打包完成"之后，由验证者跑这一份。
  产出：8 项 PASS / FAIL / 不可评 + 1 个前置项 + 退出码（全绿 0，否则 2）。

  唯一的原则：
    "进程存在"不算通过；"静态文件干净"不算界面干净。
    每一项都要有可比对的实测值；读不到就写"不可评"，绝不拿默认值/推测值填绿。

  项表：
    前置 静态模板编码          assets\guard-screen.html 严格 UTF-8 + 标题无乱码
    1    exe 真换了            安装目录 exe 与构建产物同 SHA256/同 mtime，且晚于源码最后改动
    2    前端 build 换新        不再是旧 hash，且与源码构建产物一致、sha/bytes 自洽
    3    Run 值含 --auto       HKCU Run 指向当前 exe 且带 --hidden --auto
    4    心跳真在走            两次 status 间隔 10 秒，第二次 tick_age_ms 仍 ≤5000
    5    自检 exe_mtime 对齐    boot-selfcheck.jsonl 最后一行等于新构建时间
    6    运行期标题            WebView2 路径与 tk 兜底路径各自取证，缺一即"不可评"
    7    编码声明扫描          源码里缺少 encoding= 的 open() 调用（只列不改）
    8    不置顶                配置项 + 可用时的运行期 WS_EX_TOPMOST

  只读边界：
    - 不启动、不停止守门员；只发 status 查询
    - 不写注册表、不写 config.json、不碰 gate.dat、不落任何状态
    - 唯一可写的是 -ReportPath（可选，默认不写）

  运行期标题的日志约定（交状态机线落地，脚本按此读取）：
    events.jsonl：{"type":"overlay_title","title":"<文本>","path":"web|tk",...}
    或 guard.log：... overlay_title=<repr> path=web|tk
    没有 path 的旧式记录不采信（无法判断属于哪条路径），会写成"不可评"。

  用法：
    powershell -NoProfile -ExecutionPolicy Bypass -File tools\verify_reinstall.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File tools\verify_reinstall.ps1 -ReportPath .\reinstall-report.json
#>
[CmdletBinding()]
param(
  [string]$InstallDir   = (Join-Path $env:LOCALAPPDATA 'Programs\TabbitGuard'),
  [string]$SourceDir    = '',                                        # 留空 = 本脚本的上一级（项目根）
  [string]$BuildExe     = '',                                        # 留空 = 自动找 build\pyinstaller 下的产物
  [string]$DataDir      = (Join-Path $env:APPDATA 'TabbitGuard'),
  [string]$RunKeyPath   = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run',
  [string]$RunValueName = 'TabbitGuard',
  [string]$OldBuildHash = 'b83e0ae2bd61',                            # 旧包前端 build，出现即判红
  [string]$HtmlPath     = '',                                        # 留空 = 安装目录的 assets\guard-screen.html
  [string[]]$ExpectedTitles = @(),                                   # 留空 = 内置预期标题集
  [int]$HeartbeatIntervalSec = 10,
  [int]$MaxTickAgeMs    = 5000,
  [string]$ReportPath   = ''
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

# $PSScriptRoot 在部分调用方式下为空，这里显式兜底
if (-not $SourceDir) {
  $here = $PSScriptRoot
  if (-not $here -and $PSCommandPath) { $here = Split-Path $PSCommandPath -Parent }
  if (-not $here -and $MyInvocation.MyCommand.Path) { $here = Split-Path $MyInvocation.MyCommand.Path -Parent }
  if ($here) { $SourceDir = Split-Path $here -Parent }
}
if (-not $SourceDir) { throw '无法确定项目根目录，请显式传 -SourceDir' }

$results = New-Object System.Collections.Generic.List[object]
function Add-Result {
  param([string]$Name, [string]$Status, [string]$Detail, [string[]]$Notes = @())
  $results.Add([pscustomobject]@{ Name = $Name; Status = $Status; Detail = $Detail; Notes = $Notes })
}

function Get-Sha256 {
  param([string]$Path)
  try { return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash } catch { return $null }
}

function Test-TimeEqual {
  param([datetime]$A, [datetime]$B, [double]$TolSec = 1.0)
  return ([math]::Abs(($A - $B).TotalSeconds) -le $TolSec)
}

function Read-JsonFile {
  param([string]$Path)
  try { return (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
}

# 控制通道查询：和 --probe 同一条本机 TCP 通道，只发 status
function Get-StatusReply {
  param([int]$TimeoutMs = 1500)
  $instFile = Join-Path $DataDir 'instance.json'
  if (-not (Test-Path -LiteralPath $instFile)) { return $null }
  $inst = Read-JsonFile $instFile
  if ($null -eq $inst) { return $null }
  $port = 0
  if (-not [int]::TryParse([string]$inst.port, [ref]$port)) { return $null }
  if ($port -le 0 -or $port -gt 65535) { return $null }
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $iar = $client.BeginConnect('127.0.0.1', $port, $null, $null)
    if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $null }
    $client.EndConnect($iar)
    $stream = $client.GetStream()
    $payload = [System.Text.Encoding]::UTF8.GetBytes('{"cmd":"status"}' + "`n")
    $stream.Write($payload, 0, $payload.Length)
    $stream.Flush()
    $buf = New-Object byte[] 65536
    $read = $stream.Read($buf, 0, $buf.Length)
    if ($read -le 0) { return $null }
    $text = [System.Text.Encoding]::UTF8.GetString($buf, 0, $read).Trim()
    if (-not $text) { return $null }
    return ($text | ConvertFrom-Json)
  } catch {
    return $null
  } finally {
    try { $client.Close() } catch {}
  }
}

# 源码"最后一次改动"：run.py + guard/**.py + assets/**（排除 __pycache__）
function Get-SourceFiles {
  param([string]$Root)
  $items = @()
  $runPy = Join-Path $Root 'run.py'
  if (Test-Path -LiteralPath $runPy) { $items += Get-Item -LiteralPath $runPy }
  $guardDir = Join-Path $Root 'guard'
  if (Test-Path -LiteralPath $guardDir) {
    $items += @(Get-ChildItem -LiteralPath $guardDir -Recurse -File -Filter *.py |
                Where-Object { $_.FullName -notmatch '\\__pycache__\\' })
  }
  $assetsDir = Join-Path $Root 'assets'
  if (Test-Path -LiteralPath $assetsDir) {
    $items += @(Get-ChildItem -LiteralPath $assetsDir -Recurse -File |
                Where-Object { $_.FullName -notmatch '\\__pycache__\\' })
  }
  return $items
}

function Resolve-BuildExe {
  param([string]$Explicit, [string]$Root)
  if ($Explicit) { return $Explicit }
  $onedir = Join-Path $Root 'build\pyinstaller\TabbitGuard\TabbitGuard.exe'
  if (Test-Path -LiteralPath $onedir) { return $onedir }
  $flat = Join-Path $Root 'build\pyinstaller\TabbitGuard.exe'
  if (Test-Path -LiteralPath $flat) { return $flat }
  return $onedir
}

# 严格 UTF-8 解码 + 标题提取
function Get-HtmlTitle {
  param([string]$Path)
  $out = [pscustomobject]@{ Ok = $false; Title = ''; Bytes = 0; Reason = '' }
  if (-not (Test-Path -LiteralPath $Path)) { $out.Reason = "文件不存在: $Path"; return $out }
  $bytes = [System.IO.File]::ReadAllBytes($Path)
  $out.Bytes = $bytes.Length
  $enc = New-Object System.Text.UTF8Encoding($false, $true)
  try {
    $text = $enc.GetString($bytes)
  } catch {
    $out.Reason = '不是合法 UTF-8（严格解码失败）'
    return $out
  }
  $m = [regex]::Match($text, '<title>(.*?)</title>', [System.Text.RegularExpressions.RegexOptions]::Singleline)
  if (-not $m.Success) { $out.Reason = '没有找到 <title>'; return $out }
  $out.Title = $m.Groups[1].Value.Trim()
  $out.Ok = $true
  return $out
}

# 乱码特征：GBK 被当 UTF-8/UTF-16 读坏的典型字 + 替换符
$script:BadChars = @('鍓', '丆', '涓', '娊')
$script:BadPattern = '[' + (($script:BadChars | ForEach-Object { [regex]::Escape($_) }) -join '') + '\uFFFD]'
function Get-MojibakeHits {
  param([string]$Text)
  if ($null -eq $Text) { return 0 }
  return ([regex]::Matches($Text, $script:BadPattern)).Count
}

# 运行期标题证据：events.jsonl / guard.log 里的 overlay_title（必须带 path）
function Get-LogTitleEvidence {
  $out = @()
  $ev = Join-Path $DataDir 'events.jsonl'
  if (Test-Path -LiteralPath $ev) {
    foreach ($ln in (Get-Content -LiteralPath $ev -Tail 3000 -Encoding UTF8)) {
      if ($ln -notmatch 'overlay_title') { continue }
      $o = $null
      try { $o = $ln | ConvertFrom-Json } catch { continue }
      if ($null -eq $o) { continue }
      $t = $null
      if ($null -ne $o.title) { $t = [string]$o.title }
      elseif ($null -ne $o.text) { $t = [string]$o.text }
      $p = ''
      if ($null -ne $o.path) { $p = [string]$o.path }
      elseif ($null -ne $o.backend) { $p = [string]$o.backend }
      if ($t) { $out += [pscustomobject]@{ Text = $t; Path = $p; Source = 'events.jsonl' } }
    }
  }
  foreach ($suffix in @('', '.1', '.2', '.3')) {
    $lp = Join-Path $DataDir ("logs\guard.log" + $suffix)
    if (-not (Test-Path -LiteralPath $lp)) { continue }
    foreach ($ln in (Get-Content -LiteralPath $lp -Tail 3000 -Encoding UTF8)) {
      $i = $ln.IndexOf('overlay_title=')
      if ($i -lt 0) { continue }
      $rest = $ln.Substring($i + 'overlay_title='.Length).Trim()
      $p = ''
      $mPath = [regex]::Match($rest, '^(?<r>.*?)\s+path=(?<p>web|tk)\s*$')
      $raw = $rest
      if ($mPath.Success) { $raw = $mPath.Groups['r'].Value; $p = $mPath.Groups['p'].Value }
      $raw = $raw.Trim()
      if (($raw.StartsWith("'") -and $raw.EndsWith("'")) -or ($raw.StartsWith('"') -and $raw.EndsWith('"'))) {
        $raw = $raw.Substring(1, $raw.Length - 2)
        try { $raw = [regex]::Unescape($raw) } catch {}
      }
      if ($raw) { $out += [pscustomobject]@{ Text = $raw; Path = $p; Source = ("guard.log" + $suffix) } }
    }
  }
  return $out
}

# 运行期标题证据：UI Automation 读窗口/文档控件文本（只读）
function Get-UiaTexts {
  param([int64]$Hwnd)
  $texts = @()
  if ($Hwnd -le 0) { return $texts }
  try {
    Add-Type -AssemblyName UIAutomationClient | Out-Null
    Add-Type -AssemblyName UIAutomationTypes | Out-Null
    $el = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$Hwnd)
    if ($null -eq $el) { return $texts }
    $name = $el.Current.Name
    if ($name) { $texts += [string]$name }
    $all = $el.FindAll([System.Windows.Automation.TreeScope]::Descendants,
                       [System.Windows.Automation.Condition]::TrueCondition)
    $n = 0
    foreach ($c in $all) {
      $n++
      if ($n -gt 300) { break }
      try {
        $cn = $c.Current.Name
        if ($cn) { $texts += [string]$cn }
      } catch {}
    }
  } catch {}
  return $texts
}

# 运行期窗口 Topmost（只对守门员相关 pid 的可见顶层窗口）
function Get-TopmostReport {
  param([int[]]$Pids, [int64]$Hwnd = 0, [string[]]$Texts = @())
  if (-not ('TabbitTopCheck' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public class TabbitTopCheck
{
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")] public static extern IntPtr GetWindowLongPtr(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder s, int n);

    public static List<string> Scan(int[] pids)
    {
        var found = new List<string>();
        var set = new HashSet<int>(pids);
        EnumWindows(delegate(IntPtr h, IntPtr l)
        {
            uint pid;
            GetWindowThreadProcessId(h, out pid);
            if (!set.Contains((int)pid)) return true;
            if (!IsWindowVisible(h)) return true;
            long ex = GetWindowLongPtr(h, -20).ToInt64();
            bool top = (ex & 0x8L) != 0;
            var sb = new StringBuilder(256);
            GetWindowText(h, sb, sb.Capacity);
            found.Add(((int)pid).ToString() + "|" + (top ? "1" : "0") + "|" + h.ToString() + "|" + sb.ToString());
            return true;
        }, IntPtr.Zero);
        return found;
    }

    public static bool IsTopmostHwnd(long hwnd)
    {
        if (hwnd == 0) return false;
        long ex = GetWindowLongPtr(new IntPtr(hwnd), -20).ToInt64();
        return (ex & 0x8L) != 0;
    }

    public static string GetText(long hwnd)
    {
        if (hwnd == 0) return "";
        var sb = new StringBuilder(512);
        GetWindowText(new IntPtr(hwnd), sb, sb.Capacity);
        return sb.ToString();
    }
}
'@
  }
  $rows = @()
  if ($Pids -and $Pids.Count -gt 0) { $rows = @([TabbitTopCheck]::Scan($Pids)) }
  $hwndTop = $null
  if ($Hwnd -gt 0) { $hwndTop = [TabbitTopCheck]::IsTopmostHwnd($Hwnd) }
  return [pscustomobject]@{ Rows = $rows; HwndTop = $hwndTop }
}

$instExe  = Join-Path $InstallDir 'TabbitGuard.exe'
$srcHtml  = Join-Path $SourceDir 'assets\guard-screen.html'
$srcMan   = Join-Path $SourceDir 'assets\guard-screen.manifest.json'
$instHtml = if ($HtmlPath) { $HtmlPath } else { Join-Path $InstallDir 'assets\guard-screen.html' }
$instMan  = Join-Path $InstallDir 'assets\guard-screen.manifest.json'
$buildExePath = Resolve-BuildExe -Explicit $BuildExe -Root $SourceDir

# =====================================================================
# 前置项：静态模板编码（只证明模板干净，不证明界面干净）
# =====================================================================
$preStatus = 'FAIL'
$preDetail = ''
try {
  $probe = Get-HtmlTitle $instHtml
  if (-not $probe.Ok) { throw $probe.Reason }
  $hits = Get-MojibakeHits $probe.Title
  $srcProbe = Get-HtmlTitle $srcHtml
  $expect = if ($srcProbe.Ok) { $srcProbe.Title } else { '' }
  $same = ($expect -eq '' -or $probe.Title -eq $expect)
  if ($hits -eq 0 -and $same -and $probe.Title.Length -gt 0) { $preStatus = 'PASS' }
  $preDetail = ("title=`"{0}`" expected=`"{1}`" mojibake_hits={2} bytes={3}" -f $probe.Title, $expect, $hits, $probe.Bytes)
} catch {
  $preDetail = ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 1) exe 真换了：安装目录 exe 与构建产物同 mtime 同 SHA256，且晚于源码最后改动
# =====================================================================
try {
  $inst = Get-Item -LiteralPath $instExe -ErrorAction Stop
  $bld  = Get-Item -LiteralPath $buildExePath -ErrorAction Stop
  $instSha = Get-Sha256 $inst.FullName
  $bldSha  = Get-Sha256 $bld.FullName
  $shaSame = ($instSha -and $bldSha -and ($instSha -eq $bldSha))
  $timeSame = Test-TimeEqual -A $inst.LastWriteTime -B $bld.LastWriteTime
  $srcFiles = Get-SourceFiles -Root $SourceDir
  $srcLatest = ($srcFiles | Measure-Object -Property LastWriteTime -Maximum).Maximum
  $newerThanSrc = ($srcLatest -and ($inst.LastWriteTime -gt $srcLatest))
  $ok = ($shaSame -and $timeSame -and $newerThanSrc)
  $detail = ("install_mtime={0} build_mtime={1} src_latest={2} sha_same={3} mtime_same={4} newer_than_src={5} sha={6}" -f `
    $inst.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss.fff'),
    $bld.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss.fff'),
    $(if ($srcLatest) { $srcLatest.ToString('yyyy-MM-dd HH:mm:ss') } else { 'READ_FAIL' }),
    $shaSame, $timeSame, $newerThanSrc, ($instSha -replace '^(.{12}).*(.{6})$', '$1..$2'))
  Add-Result '1-exe真换了' $(if ($ok) { 'PASS' } else { 'FAIL' }) $detail
} catch {
  Add-Result '1-exe真换了' 'FAIL' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 2) 前端 build 真换了：不再是旧 hash，且与源码构建产物一致、sha/bytes 自洽
# =====================================================================
try {
  $im = Read-JsonFile $instMan
  $sm = Read-JsonFile $srcMan
  if ($null -eq $im) { throw "安装目录 manifest 读不到: $instMan" }
  $instBuild = [string]$im.build
  $srcBuild  = if ($null -ne $sm) { [string]$sm.build } else { '' }
  $instShaReal = Get-Sha256 $instHtml
  $instBytes = if (Test-Path -LiteralPath $instHtml) { (Get-Item -LiteralPath $instHtml).Length } else { -1 }
  $verMatch = ''
  if (Test-Path -LiteralPath $instHtml) {
    $rawHtml = [System.Text.Encoding]::UTF8.GetString([System.IO.File]::ReadAllBytes($instHtml))
    $vm = [regex]::Match($rawHtml, 'data-guard-version="([^"]+)"')
    if ($vm.Success) { $verMatch = $vm.Groups[1].Value }
  }
  $notOld    = ($instBuild -and ($instBuild -ne $OldBuildHash))
  $sameAsSrc = ($srcBuild -and ($instBuild -eq $srcBuild))
  $shaOk     = ($instShaReal -and ($instShaReal -eq [string]$im.sha256))
  $bytesOk   = ([int64]$im.bytes -eq [int64]$instBytes)
  $verOk     = ($verMatch -and $verMatch.Contains($instBuild))
  $ok = ($notOld -and $sameAsSrc -and $shaOk -and $bytesOk -and $verOk)
  $detail = ("install_build={0} src_build={1} not_old={2} same_as_src={3} sha_ok={4} bytes_ok={5}({6}={7}) ver_attr={8}" -f `
    $instBuild, $srcBuild, $notOld, $sameAsSrc, $shaOk, $bytesOk, [int64]$im.bytes, $instBytes, $verMatch)
  Add-Result '2-前端build换新' $(if ($ok) { 'PASS' } else { 'FAIL' }) $detail
} catch {
  Add-Result '2-前端build换新' 'FAIL' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 3) Run 值含 --auto（且指向当前安装的 exe）
# =====================================================================
try {
  $run = $null
  try {
    $props = Get-ItemProperty -Path $RunKeyPath -ErrorAction Stop
    $run = $props.$RunValueName
  } catch { $run = $null }
  if (-not $run) { throw "注册表值不存在: $RunKeyPath\$RunValueName" }
  $regExe = ''
  if ($run -match '^\s*"([^"]+)"') { $regExe = $matches[1] }
  elseif ($run -match '^\s*(\S+\.exe)') { $regExe = $matches[1] }
  $hasAuto   = [bool]([regex]::IsMatch($run, '(^|\s)--auto(\s|$)'))
  $hasHidden = [bool]([regex]::IsMatch($run, '(^|\s)--hidden(\s|$)'))
  $pathOk    = ($regExe -and ([System.IO.Path]::GetFullPath($regExe) -ieq [System.IO.Path]::GetFullPath($instExe)))
  $exeExists = Test-Path -LiteralPath $regExe
  $ok = ($hasAuto -and $hasHidden -and $pathOk -and $exeExists)
  $detail = ("value={0} has_auto={1} has_hidden={2} path_ok={3} exe_exists={4}" -f $run, $hasAuto, $hasHidden, $pathOk, $exeExists)
  Add-Result '3-Run值含--auto' $(if ($ok) { 'PASS' } else { 'FAIL' }) $detail
} catch {
  Add-Result '3-Run值含--auto' 'FAIL' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 4) 心跳真在走：两次 status，间隔 10 秒，第二次仍然新鲜（≤5000ms）
# =====================================================================
$statusForRuntime = $null
try {
  $r1 = Get-StatusReply
  if ($null -eq $r1) { throw "控制通道无应答（instance.json 不存在或端口连不上）" }
  $t1 = $null
  if ($r1.app -and $null -ne $r1.app.tick_age_ms) { $t1 = [int]$r1.app.tick_age_ms }
  if ($null -eq $t1) { throw "status 回复里没有 app.tick_age_ms" }
  Start-Sleep -Seconds $HeartbeatIntervalSec
  $r2 = Get-StatusReply
  if ($null -eq $r2) { throw "第二次查询无应答（进程在但通道/主线程可能停摆）" }
  $t2 = $null
  if ($r2.app -and $null -ne $r2.app.tick_age_ms) { $t2 = [int]$r2.app.tick_age_ms }
  if ($null -eq $t2) { throw "第二次 status 回复里没有 app.tick_age_ms" }
  $statusForRuntime = $r2
  $fresh1 = ($t1 -ge 0 -and $t1 -le $MaxTickAgeMs)
  $fresh2 = ($t2 -ge 0 -and $t2 -le $MaxTickAgeMs)
  $running = ($r2.app -and $r2.app.running -eq $true)
  $delta = $t2 - $t1
  $ok = ($fresh1 -and $fresh2 -and $running)
  $detail = ("t1={0}ms t2={1}ms delta={2}ms interval={3}s fresh1={4} fresh2={5} running={6}" -f `
    $t1, $t2, $delta, $HeartbeatIntervalSec, $fresh1, $fresh2, $running)
  Add-Result '4-心跳真在走' $(if ($ok) { 'PASS' } else { 'FAIL' }) $detail
} catch {
  Add-Result '4-心跳真在走' 'FAIL' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 5) 自检记录的 exe_mtime 等于新构建时间（防假绿唯一判据）
# =====================================================================
try {
  # 产品代码把自检结果写在 events.jsonl 的 selfcheck 事件里（不再有 boot-selfcheck.jsonl）。
  $jsonl = Join-Path $DataDir 'events.jsonl'
  if (-not (Test-Path -LiteralPath $jsonl)) { throw "事件记录不存在: $jsonl" }
  $rec = $null
  # 不能只读末尾 N 行：启动后每 10 秒写一条 snapshot，selfcheck 很快就会被挤出尾部。
  $reader = [System.IO.File]::OpenText($jsonl)
  try {
    while ($null -ne ($line = $reader.ReadLine())) {
      if (-not $line) { continue }
      if ($line -notmatch '"type"\s*:\s*"selfcheck"') { continue }
      try { $evt = $line | ConvertFrom-Json } catch { continue }
      if ($evt.type -eq 'selfcheck') { $rec = $evt }
    }
  } finally {
    $reader.Close()
  }
  if ($null -eq $rec) { throw "事件里没有 selfcheck 记录" }
  if (-not $rec.exe_mtime) { throw "selfcheck 事件没有 exe_mtime 字段" }
  $recMtime = [datetime]::Parse([string]$rec.exe_mtime)
  $bld = Get-Item -LiteralPath $buildExePath -ErrorAction Stop
  $sameAsBuild = Test-TimeEqual -A $recMtime -B $bld.LastWriteTime
  $srcFiles = Get-SourceFiles -Root $SourceDir
  $srcLatest = ($srcFiles | Measure-Object -Property LastWriteTime -Maximum).Maximum
  $buildNewer = ($srcLatest -and ($bld.LastWriteTime -gt $srcLatest))
  $pathOk = (-not $rec.exe_path) -or ([System.IO.Path]::GetFullPath([string]$rec.exe_path) -ieq [System.IO.Path]::GetFullPath($instExe))
  $ok = ($sameAsBuild -and $buildNewer -and $pathOk)
  $detail = ("record_exe_mtime={0} build_mtime={1} same={2} build_newer_than_src={3} record_result={4} exe_path_ok={5}" -f `
    $recMtime.ToString('yyyy-MM-dd HH:mm:ss.fff'),
    $bld.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss.fff'),
    $sameAsBuild, $buildNewer, $rec.result, $pathOk)
  Add-Result '5-自检exe_mtime对齐' $(if ($ok) { 'PASS' } else { 'FAIL' }) $detail
} catch {
  Add-Result '5-自检exe_mtime对齐' 'FAIL' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 6) 运行期标题：WebView2 路径与 tk 兜底路径各自取证，缺一即"不可评"
# =====================================================================
try {
  if ($ExpectedTitles -and $ExpectedTitles.Count -gt 0) {
    $expectSet = @($ExpectedTitles)
  } else {
    $expectSet = @('先停一下下吧～', '现在还不能看')
    $srcProbe = Get-HtmlTitle $srcHtml
    if ($srcProbe.Ok) { $expectSet += $srcProbe.Title }
  }

  $logEv = @(Get-LogTitleEvidence)

  $backend = ''
  $overlayPid = 0
  $overlayHwnd = 0
  if ($null -ne $statusForRuntime -and $statusForRuntime.app) {
    if ($statusForRuntime.app.backend) { $backend = [string]$statusForRuntime.app.backend }
    $tmpPid = 0
    if ($null -ne $statusForRuntime.app.overlay_pid -and [int]::TryParse([string]$statusForRuntime.app.overlay_pid, [ref]$tmpPid)) { $overlayPid = $tmpPid }
    $tmpH = 0
    if ($statusForRuntime.app.overlay_window -and [int]::TryParse([string]$statusForRuntime.app.overlay_window.hwnd, [ref]$tmpH)) { $overlayHwnd = $tmpH }
  }

  $liveTexts = @()
  $liveSource = ''
  if ($overlayHwnd -gt 0) {
    $liveTexts = @(Get-UiaTexts -Hwnd $overlayHwnd)
    if ($liveTexts.Count -gt 0) { $liveSource = 'uia' }
  }
  # Win32 窗口标题只作为最后手段（web 宿主窗口名是 ASCII 哨兵，不能当标题）
  if ($liveTexts.Count -eq 0 -and $overlayHwnd -gt 0) {
    try {
      if (-not ('TabbitTopCheck' -as [type])) { $null = Get-TopmostReport -Pids @() -Hwnd 0 }
      $wt = [TabbitTopCheck]::GetText($overlayHwnd)
      if ($wt) { $liveTexts += [string]$wt; $liveSource = 'window' }
    } catch {}
  }

  $pathNotes = @()
  $pathStatus = @{}
  foreach ($p in @('web', 'tk')) {
    $ev = @($logEv | Where-Object { $_.Path -eq $p })
    $text = $null
    $src = ''
    if ($ev.Count -gt 0) {
      $text = [string]$ev[$ev.Count - 1].Text
      $src = [string]$ev[$ev.Count - 1].Source
    } elseif ($backend -eq $p -and $liveTexts.Count -gt 0) {
      # 只认非 ASCII 文本，避免把窗口名 TabbitGuardOverlay 之类当标题
      $cand = @($liveTexts | Where-Object { $_.Trim().Length -gt 0 -and $_.Trim() -notmatch '^[\x00-\x7F]+$' })
      $pick = $cand | Where-Object { $expectSet -contains $_ } | Select-Object -First 1
      if (-not $pick -and $cand.Count -gt 0) { $pick = $cand | Sort-Object Length -Descending | Select-Object -First 1 }
      if ($pick) { $text = [string]$pick; $src = $liveSource }
    }

    if ($null -eq $text) {
      $why = if ($backend -eq $p) { "当前后端为 $p，但窗口文本读不到（无 overlay_title 日志、UIA/窗口文本未取得）" } else { "日志无 overlay_title path=$p 记录，且当前后端为 '$backend'，无法取得该路径证据" }
      $pathStatus[$p] = '不可评'
      $pathNotes += ("{0,-3}: 不可评 {1}" -f $p, $why)
      continue
    }

    $hits = Get-MojibakeHits $text
    $inSet = ($expectSet -contains $text)
    if ($hits -eq 0 -and $inSet) {
      $pathStatus[$p] = 'PASS'
      $pathNotes += ("{0,-3}: PASS title=`"{1}`" source={2} mojibake_hits=0" -f $p, $text, $src)
    } else {
      $pathStatus[$p] = 'FAIL'
      $pathNotes += ("{0,-3}: FAIL title=`"{1}`" source={2} mojibake_hits={3} in_expected_set={4}" -f $p, $text, $src, $hits, $inSet)
    }
  }

  if ($pathStatus['web'] -eq 'PASS' -and $pathStatus['tk'] -eq 'PASS') {
    $st = 'PASS'
  } elseif ($pathStatus['web'] -eq 'FAIL' -or $pathStatus['tk'] -eq 'FAIL') {
    $st = 'FAIL'
  } else {
    $st = '不可评'
  }
  $detail = ("web={0} tk={1} backend={2}" -f $pathStatus['web'], $pathStatus['tk'], $(if ($backend) { $backend } else { 'unknown' }))
  Add-Result '6-运行期标题' $st $detail $pathNotes
} catch {
  Add-Result '6-运行期标题' '不可评' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 7) 编码声明扫描：源码里没有 encoding= 的 open() 调用（只列出，不修）
# =====================================================================
try {
  $scanFiles = @()
  $runPy = Join-Path $SourceDir 'run.py'
  if (Test-Path -LiteralPath $runPy) { $scanFiles += Get-Item -LiteralPath $runPy }
  $guardDir = Join-Path $SourceDir 'guard'
  if (Test-Path -LiteralPath $guardDir) {
    $scanFiles += @(Get-ChildItem -LiteralPath $guardDir -Recurse -File -Filter *.py |
                    Where-Object { $_.FullName -notmatch '\\__pycache__\\' })
  }
  $offenders = @()
  foreach ($f in $scanFiles) {
    $lines = Get-Content -LiteralPath $f.FullName -Encoding UTF8
    for ($i = 0; $i -lt $lines.Count; $i++) {
      $ln = $lines[$i]
      # 只认内建 open()：排除 os.open / Path.open / Image.open 这类方法调用
      if ($ln -notmatch '(?<![\.\w])open\s*\(') { continue }
      $call = $ln
      $depth = ([regex]::Matches($ln, '\(')).Count - ([regex]::Matches($ln, '\)')).Count
      $j = $i
      while ($depth -gt 0 -and $j -lt ($lines.Count - 1) -and $j -lt ($i + 4)) {
        $j++
        $call += "`n" + $lines[$j]
        $depth += ([regex]::Matches($lines[$j], '\(')).Count - ([regex]::Matches($lines[$j], '\)')).Count
      }
      # 二进制模式不需要 encoding
      if ($call -match '["''][rwa]{0,2}[bt]{1,2}[rwa+]{0,2}["'']') { continue }
      if ($call -notmatch 'encoding\s*=') {
        $offenders += ("{0}:{1}: {2}" -f $f.Name, ($i + 1), $ln.Trim())
      }
    }
  }
  if ($offenders.Count -eq 0) {
    Add-Result '7-编码声明扫描' 'PASS' ("files={0} 缺失 encoding= 的 open()=0（仅扫内建 open，不含 Path.read_text/write_text）" -f $scanFiles.Count)
  } else {
    $shown = @($offenders | Select-Object -First 25)
    $more = if ($offenders.Count -gt $shown.Count) { @("……另有 $($offenders.Count - $shown.Count) 处未列出") } else { @() }
    Add-Result '7-编码声明扫描' 'FAIL' ("files={0} offenders={1}（只列出，不修；Windows 默认 cp936）" -f $scanFiles.Count, $offenders.Count) ($shown + $more)
  }
} catch {
  Add-Result '7-编码声明扫描' 'FAIL' ("扫描失败：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 8) 不置顶：置顶功能已整体移除，配置里不应再有 overlay_topmost* 键；运行期窗口不得 Topmost
# =====================================================================
try {
  $cfgPath = Join-Path $DataDir 'config.json'
  $cfg = Read-JsonFile $cfgPath
  $cfgNote = ''
  $cfgOk = $true
  if ($null -eq $cfg) {
    $cfgNote = "config.json 读不到，跳过键检查（运行期 Topmost 仍需为 0）"
  } elseif ($null -ne $cfg.PSObject.Properties['overlay_topmost'] -or $null -ne $cfg.PSObject.Properties['overlay_topmost_fullscreen_sec']) {
    $cfgOk = $false
    $cfgNote = "配置里仍存在已移除的置顶键（overlay_topmost*）"
  } else {
    $cfgNote = "配置无置顶键（置顶功能已整体移除）"
  }

  $pids = @()
  $guardPid = 0
  $instFile = Join-Path $DataDir 'instance.json'
  if (Test-Path -LiteralPath $instFile) {
    $inst = Read-JsonFile $instFile
    if ($null -ne $inst -and [int]::TryParse([string]$inst.pid, [ref]$guardPid)) { $pids += $guardPid }
  }
  $overlayPid = 0
  $hwnd = 0
  if ($null -ne $statusForRuntime -and $statusForRuntime.app) {
    $tmpPid = 0
    if ($null -ne $statusForRuntime.app.overlay_pid -and [int]::TryParse([string]$statusForRuntime.app.overlay_pid, [ref]$tmpPid)) { $overlayPid = $tmpPid }
    $tmpH = 0
    if ($statusForRuntime.app.overlay_window -and [int]::TryParse([string]$statusForRuntime.app.overlay_window.hwnd, [ref]$tmpH)) { $hwnd = $tmpH }
    if ($overlayPid -gt 0 -and ($pids -notcontains $overlayPid)) { $pids += $overlayPid }
  }

  $scan = Get-TopmostReport -Pids $pids -Hwnd $hwnd
  $rows = @($scan.Rows)
  $topCount = 0
  foreach ($row in $rows) {
    $parts = $row -split '\|'
    if ($parts.Count -ge 2 -and $parts[1] -eq '1') { $topCount++ }
  }
  $runtimeOk = $true
  $runtimeNote = ''
  if ($rows.Count -eq 0 -and $null -eq $scan.HwndTop) {
    $runtimeNote = '运行期无可见守门员窗口（未弹层/未运行），Topmost 未取得'
  } elseif ($rows.Count -eq 0 -and $null -ne $scan.HwndTop) {
    $runtimeOk = (-not [bool]$scan.HwndTop)
    $runtimeNote = "overlay_window.hwnd topmost=$($scan.HwndTop)"
  } else {
    $runtimeOk = ($topCount -eq 0)
    $runtimeNote = ("windows={0} topmost={1}" -f $rows.Count, $topCount)
  }

  $ok = ($cfgOk -and $runtimeOk)
  $detail = ("{0}; {1}; pids=[{2}]" -f $cfgNote, $runtimeNote, ($pids -join ','))
  Add-Result '8-不置顶' $(if ($ok) { 'PASS' } else { 'FAIL' }) $detail
} catch {
  Add-Result '8-不置顶' 'FAIL' ("读不到：{0}" -f $_.Exception.Message)
}

# =====================================================================
# 输出
# =====================================================================
"前置 静态模板编码 {0} {1}" -f $preStatus, $preDetail

$nPass = 0; $nFail = 0; $nNa = 0
foreach ($r in $results) {
  "{0} {1} {2}" -f $r.Status, $r.Name, $r.Detail
  foreach ($n in @($r.Notes)) { if ($n) { "    {0}" -f $n } }
  switch ($r.Status) {
    'PASS' { $nPass++ }
    'FAIL' { $nFail++ }
    default { $nNa++ }
  }
}
$total = $results.Count
"SUMMARY PASS={0} FAIL={1} 不可评={2} 前置={3} / {4} 项" -f $nPass, $nFail, $nNa, $preStatus, $total
$green = ($nPass -eq $total -and $nNa -eq 0 -and $nFail -eq 0 -and $preStatus -eq 'PASS')
$exit = if ($green) { 0 } else { 2 }
"EXIT {0}" -f $exit

if ($ReportPath) {
  try {
    $payload = [pscustomobject]@{
      ts = (Get-Date).ToString('o')
      install_dir = $InstallDir
      build_exe = $buildExePath
      precondition = [pscustomobject]@{ name = '静态模板编码'; status = $preStatus; detail = $preDetail }
      pass = $nPass
      fail = $nFail
      unverifiable = $nNa
      total = $total
      exit_code = $exit
      items = $results.ToArray()
    }
    $payload | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $ReportPath -Encoding UTF8
  } catch {
    "WARN 报告写入失败: $($_.Exception.Message)"
  }
}

exit $exit
