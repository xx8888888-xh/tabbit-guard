"""构建带图标的启动器 TabbitGuard.exe。

用系统自带的 .NET Framework csc.exe 把一段 C# 启动器编译成 winexe：
双击（无参数）用 .venv 里的 pythonw.exe 无窗口启动 run.py --launch-browser（先出密码窗）；
调用者带参数时（如 --hidden、--probe、--preview x.png）原样转发给 run.py。
不联网、不安装依赖，重复运行会覆盖旧 exe。
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "TabbitGuard.exe"
ICO = ROOT / "assets" / "icons" / "app-icon.ico"
BUILD_DIR = ROOT / "build"

# csc.exe 候选：优先 64 位 .NET 4.0，再退 3.5 / 32 位目录
CSC_CANDIDATES = (
    Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
    Path(r"C:\Windows\Microsoft.NET\Framework64\v3.5\csc.exe"),
    Path(r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"),
    Path(r"C:\Windows\Microsoft.NET\Framework\v3.5\csc.exe"),
)

# C# 启动器：找 pythonw -> 拼参数 -> 无窗口启动 run.py
CSHARP_SOURCE = r"""using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

class TabbitGuardLauncher
{
    // 项目目录 = exe 所在目录（双击或计划任务启动时就是项目根目录）
    static string ProjectRoot()
    {
        return AppDomain.CurrentDomain.BaseDirectory;
    }

    // 在 PATH 的各目录里查找可执行文件；找不到返回 null
    static string FindOnPath(string fileName)
    {
        string path = Environment.GetEnvironmentVariable("PATH");
        if (path == null) return null;
        string[] dirs = path.Split(';');
        for (int i = 0; i < dirs.Length; i++)
        {
            string dir = dirs[i].Trim().Trim('"');
            if (dir.Length == 0) continue;
            string candidate = Path.Combine(dir, fileName);
            if (File.Exists(candidate)) return candidate;
        }
        return null;
    }

    // 参数简单转义：整体加双引号，内部双引号转成 \"
    static string Quote(string arg)
    {
        return "\"" + arg.Replace("\"", "\\\"") + "\"";
    }

    // 出错时弹窗提示并退出码 1
    static void Fail(string message)
    {
        MessageBox.Show(message, "Tabbit Guard", MessageBoxButtons.OK, MessageBoxIcon.Error);
        Environment.Exit(1);
    }

    static void Main(string[] args)
    {
        string root = ProjectRoot();
        string runPy = Path.Combine(root, "run.py");
        if (!File.Exists(runPy))
        {
            Fail("找不到 run.py：\r\n" + runPy);
            return;
        }

        // pythonw 优先项目虚拟环境，其次 PATH 上的 pythonw.exe
        string pythonw = Path.Combine(root, ".venv" + Path.DirectorySeparatorChar + "Scripts" + Path.DirectorySeparatorChar + "pythonw.exe");
        if (!File.Exists(pythonw)) pythonw = FindOnPath("pythonw.exe");
        if (pythonw == null || !File.Exists(pythonw))
        {
            Fail("找不到 pythonw.exe（既不在 .venv\\Scripts 下，也不在 PATH 里）：\r\n" + root);
            return;
        }

        // 无参数 = 打开浏览器（先出密码窗）；有参数时原样转发给 run.py
        string arguments;
        if (args.Length == 0)
        {
            arguments = Quote(runPy) + " --launch-browser";
        }
        else
        {
            arguments = Quote(runPy);
            for (int i = 0; i < args.Length; i++)
            {
                arguments += " " + Quote(args[i]);
            }
        }

        ProcessStartInfo psi = new ProcessStartInfo(pythonw, arguments);
        psi.UseShellExecute = false;   // 直接 CreateProcess，不弹 shell
        psi.CreateNoWindow = true;     // 无控制台窗口
        psi.WorkingDirectory = root;   // 保证 run.py 相对路径可用
        try
        {
            Process.Start(psi);
        }
        catch (Exception ex)
        {
            Fail("启动 pythonw.exe 失败：\r\n" + ex.Message);
        }
    }
}
"""


def find_csc() -> Path | None:
    """返回本机可用的 csc.exe 路径。"""
    for cand in CSC_CANDIDATES:
        if cand.exists():
            return cand
    return None


def compile_exe(csc: Path) -> int | None:
    """编译 exe；成功返回 None，失败返回 csc 的退出码。"""
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    cs = BUILD_DIR / "tabbit_guard_launcher.cs"
    cs.write_text(CSHARP_SOURCE, encoding="utf-8-sig")  # 带 BOM，老 csc 才认 UTF-8 中文

    if EXE.exists():
        EXE.unlink()  # 幂等：覆盖旧产物

    cmd = [
        str(csc),
        "/nologo",
        "/target:winexe",
        "/codepage:65001",
        "/utf8output",
        f"/win32icon:{ICO}",
        "/reference:System.Windows.Forms.dll",
        f"/out:{EXE}",
        str(cs),
    ]
    shown = " ".join(f'"{c}"' if " " in c else c for c in cmd)
    print(f"csc 路径：{csc}")
    print(f"编译命令：{shown}")
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if out:
        print(out)
    if err:
        print(err)
    if r.returncode == 0 and EXE.exists():
        cs.unlink(missing_ok=True)  # 成功就不留临时源码
        try:
            BUILD_DIR.rmdir()
        except OSError:
            pass
        print(f"已生成 {EXE}（{EXE.stat().st_size} 字节）")
        return None
    print(f"编译失败（退出码 {r.returncode}），临时源码保留在 {cs}")
    return r.returncode or 1


def remove_tree(path: Path, timeout: float = 3.0) -> None:
    """Windows 上子进程可能还攥着日志文件，删除失败就重试几秒，最终失败也不报错。"""
    end = time.monotonic() + timeout
    while True:
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if time.monotonic() >= end:
                print(f"临时目录未能删除（可忽略）：{path}")
                return
            time.sleep(0.2)


def selftest() -> bool:
    """跑 `TabbitGuard.exe --preview <临时 PNG>`，20 秒内等到 >10KB 的 PNG。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="tabbit-guard-build-"))
    try:
        png = tmp_dir / "icon-selftest.png"
        # 自检也指定临时数据目录，避免污染 %APPDATA%\TabbitGuard
        cmd = [str(EXE), "--data-dir", str(tmp_dir / "data"), "--preview", str(png)]
        print("自检命令：" + " ".join(f'"{c}"' if " " in c else c for c in cmd))
        started = time.monotonic()
        proc = subprocess.Popen(cmd, cwd=str(ROOT))
        ok = False
        while time.monotonic() - started < 20.0:
            if png.exists() and png.stat().st_size > 10_000:
                ok = True
                break
            rc = proc.poll()
            if rc is not None and rc != 0:
                break  # 启动器自己报错了，不必等满 20 秒
            time.sleep(0.25)
        if not ok and png.exists():
            ok = png.stat().st_size > 10_000
        elapsed = time.monotonic() - started
        if ok:
            print(f"自检 PASS：{png.name} {png.stat().st_size} 字节，用时 {elapsed:.1f}s")
        else:
            state = f"{png.stat().st_size} 字节" if png.exists() else "文件未生成"
            print(f"自检 FAIL：等待 20 秒后 PNG {state}，启动器退出码 {proc.poll()}")
        try:
            proc.wait(timeout=3)
        except Exception:
            pass
        if png.exists():
            try:
                png.unlink()
            except OSError:
                pass
        return ok
    finally:
        remove_tree(tmp_dir)


def main() -> int:
    if not ICO.exists():
        print(f"缺少图标文件：{ICO}")
        return 1
    csc = find_csc()
    if csc is None:
        print("找不到 csc.exe（请确认 .NET Framework 4.x 已安装）。已尝试：")
        for cand in CSC_CANDIDATES:
            print(f"  {cand}")
        return 1

    failed = compile_exe(csc)
    if failed:
        return failed
    if not selftest():
        return 1
    print(f"完成：{EXE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
