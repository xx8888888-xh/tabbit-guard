"""全屏场景下的提醒旁路：静音 Toast（留通知中心痕迹）、可选提示音、退出全屏后补发。

为什么不用 `scenario=urgent`：P0 实测（docs/fullscreen-reminder-channels.md、
temp_20261108_30/P0-fullscreen-toast-verification.md）在 Win10 19045 的未打包 Win32
上，urgent 与普通通知外观相同、`AllowUrgentNotifications` 默认拒绝，且全屏时被
专注助手「全屏模式」规则整层压掉——三条都不成立。

未打包进程用 WinRT Toast 需要两件事（本模块幂等补齐，不写系统通知开关）：
1. 进程 AUMID 已设置（`icons.set_app_user_model_id` 已在做，值见 `APP_ID`）；
2. 开始菜单里有一个带 `System.AppUserModel.ID` 的快捷方式（`ensure_identity`）。

系统通知总开关是用户自己的设置：关着时 Toast 会被系统直接丢掉，本模块如实返回
False，绝不替用户改开关，也不会强行改音量。
"""
from __future__ import annotations

import base64
import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

APP_ID = "TabbitGuard.WatchGuard.1"
APP_NAME = "Tabbit Guard"

# SHQueryUserNotificationState 的返回值（shellapi.h）
QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_QUIET_TIME = 6
QUNS_APP = 7


def notification_state() -> int | None:
    """当前用户通知状态；查询失败（非 Windows / 老系统）返回 None。"""
    try:
        state = ctypes.c_int(0)
        hr = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr != 0:
            return None
        return int(state.value)
    except Exception:
        return None


def fullscreen_from_state(state: int | None) -> bool:
    """QUNS_BUSY / QUNS_RUNNING_D3D_FULL_SCREEN 视为“全屏压住了通知”。"""
    return state in (QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN)


def is_fullscreen() -> bool:
    return fullscreen_from_state(notification_state())


# ------------------------------------------------------------------ 提示音
def _message_beep() -> bool:
    """Windows 系统提示音（MB_ICONASTERISK）；系统静音/无音频设备时由系统自己跳过。"""
    import winsound

    winsound.MessageBeep(winsound.MB_ICONASTERISK)
    return True


def play_alert_sound() -> bool:
    """播一声短提示音；任何失败（静音、无声卡、winsound 不可用）都只返回 False，不抛。"""
    try:
        return bool(_message_beep())
    except Exception:
        return False


# ------------------------------------------------------------ Toast 身份与发送
_SHORTCUT_NAME = "Tabbit Guard 提醒.lnk"
_identity_ready = False

_LINK_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

[ComImport, Guid("00021401-0000-0000-C000-000000000046")]
public class ShellLinkCoClass { }

[ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IShellLinkW {
  void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cch, IntPtr pfd, uint fFlags);
  void GetIDList(out IntPtr ppidl);
  void SetIDList(IntPtr pidl);
  void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cch);
  void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
  void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cch);
  void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
  void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cch);
  void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
  void GetHotkey(out short pwHotkey);
  void SetHotkey(short wHotkey);
  void GetShowCmd(out int piShowCmd);
  void SetShowCmd(int iShowCmd);
  void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cch, out int piIcon);
  void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
  void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, uint dwReserved);
  void Resolve(IntPtr hwnd, uint fFlags);
  void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
}

[StructLayout(LayoutKind.Sequential)]
public struct PROPERTYKEY { public Guid fmtid; public uint pid; }

[StructLayout(LayoutKind.Sequential)]
public struct PROPVARIANT { public ushort vt; public ushort r1; public ushort r2; public ushort r3; public IntPtr p; public uint u; }

[ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IPropertyStore {
  void GetCount(out uint cProps);
  void GetAt(uint iProp, out PROPERTYKEY pkey);
  void GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);
  void SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);
  void Commit();
}

[ComImport, Guid("0000010b-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IPersistFile {
  void GetClassID(out Guid pClassID);
  [PreserveSig] int IsDirty();
  void Load([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, uint dwMode);
  void Save([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, bool fRemember);
  void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string pszFileName);
  void GetCurFile([MarshalAs(UnmanagedType.LPWStr)] out string ppszFileName);
}

public class ToastLink {
  public static void Create(string lnk, string target, string args, string aumid) {
    IShellLinkW link = (IShellLinkW)new ShellLinkCoClass();
    link.SetPath(target);
    if (args != null && args.Length > 0) link.SetArguments(args);
    IPropertyStore ps = (IPropertyStore)link;
    PROPERTYKEY key;
    key.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
    key.pid = 5;
    PROPVARIANT pv = new PROPVARIANT();
    pv.vt = 31;
    pv.p = Marshal.StringToCoTaskMemUni(aumid);
    ps.SetValue(ref key, ref pv);
    ps.Commit();
    ((IPersistFile)link).Save(lnk, true);
  }
}
"@
[ToastLink]::Create('@LNK@', '@TARGET@', '@ARGS@', '@AUMID@')
"""

_TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('@XML@')
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('@AUMID@').Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""

_HISTORY_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$list = [Windows.UI.Notifications.ToastNotificationManager]::History.GetHistory('@AUMID@')
foreach ($item in $list) { Write-Output $item.Content }
"""


def _start_menu_shortcut() -> Path | None:
    base = os.environ.get("APPDATA")
    if not base:
        return None
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / _SHORTCUT_NAME


def _shortcut_target() -> tuple[str, str]:
    """快捷方式指向“打开面板”：用户点它也不会做出别的事，只为给 Toast 一个身份。"""
    if getattr(sys, "frozen", False):
        return sys.executable, "--panel"
    run_py = Path(__file__).resolve().parents[1] / "run.py"
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    if pyw.exists():
        exe = pyw
    return str(exe), f'"{run_py}" --panel'


def _powershell() -> str:
    return shutil.which("powershell") or "powershell.exe"


def _ps_run(script: str, timeout: float = 15.0) -> bool:
    """跑一段 PowerShell（-EncodedCommand 传参，绕开所有引号问题）。返回是否成功退出。"""
    try:
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run([_powershell(), "-NoProfile", "-NonInteractive",
                               "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                              capture_output=True, timeout=timeout, creationflags=flags)
        return proc.returncode == 0
    except Exception:
        return False


def ensure_identity() -> bool:
    """幂等补齐 Toast 身份：HKCU 的 AUMID 登记 + 开始菜单带 AUMID 的快捷方式。

    只动本应用自己的键与自己的快捷方式，不碰系统通知开关。失败返回 False 并允许下次重试。
    """
    global _identity_ready
    if _identity_ready:
        return True
    ok = True
    try:
        import winreg

        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                               "Software\\Classes\\AppUserModelId\\" + APP_ID)
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
        winreg.SetValueEx(key, "ShowInSettings", 0, winreg.REG_DWORD, 1)
        winreg.CloseKey(key)
    except Exception:
        ok = False
    lnk = _start_menu_shortcut()
    if lnk is not None and not lnk.exists():
        target, args = _shortcut_target()
        script = (_LINK_PS.replace("@LNK@", str(lnk).replace("'", "''"))
                  .replace("@TARGET@", target.replace("'", "''"))
                  .replace("@ARGS@", args.replace("'", "''"))
                  .replace("@AUMID@", APP_ID))
        try:
            lnk.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        if not _ps_run(script):
            ok = False
    _identity_ready = ok
    return ok


def build_toast_xml(title: str, message: str, *, silent: bool) -> str:
    """ToastGeneric 两行文本；静音时用 `<audio silent="true"/>`（只留痕、不响）。"""
    duration = "long" if not silent else "short"
    audio = '<audio silent="true" />' if silent else ""
    return (f'<toast duration="{duration}"><visual><binding template="ToastGeneric">'
            f"<text>{escape(str(title))}</text><text>{escape(str(message))}</text>"
            f"</binding></visual>{audio}</toast>")


def send_toast(title: str, message: str, *, silent: bool = True) -> bool:
    """发一条 WinRT Toast。返回是否被系统接收；被通知总开关拦掉时返回 False。"""
    if not ensure_identity():
        return False
    xml = build_toast_xml(title, message, silent=silent)
    script = (_TOAST_PS.replace("@XML@", xml.replace("'", "''"))
              .replace("@AUMID@", APP_ID))
    return _ps_run(script)


def history_texts() -> list[str]:
    """读通知中心里本应用的历史（验证/诊断用）；拿不到返回空列表。"""
    try:
        encoded = base64.b64encode(_HISTORY_PS.replace("@AUMID@", APP_ID).encode("utf-16-le")).decode("ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run([_powershell(), "-NoProfile", "-NonInteractive",
                               "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                              capture_output=True, timeout=15.0, creationflags=flags,
                              text=True, encoding="utf-8", errors="replace")
        return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    except Exception:
        return []
