"""把项目冻结成可直接分发的目录 %LOCALAPPDATA%\\Programs\\TabbitGuard\\（无需 Python / .venv）。

  .\\.venv\\Scripts\\python.exe tools\\build_dist.py
  .\\.venv\\Scripts\\python.exe tools\\build_dist.py --no-selftest

产物：TabbitGuard.exe（PyInstaller onedir，无控制台）+ _internal\\ + assets\\ +
run_guard.bat + 使用说明.txt。不含测试、工具脚本、虚拟环境。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 安装位置固定在当前用户的 Programs 下：仓库/临时工作目录可能被清理或改名，
# 自启项与快捷方式一旦指过去就会静默失效，所以构建产物直接落在安装目录。
INSTALL_ROOT = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Programs"
DIST_ROOT = INSTALL_ROOT
DIST = DIST_ROOT / "TabbitGuard"
# 先在同一盘符下完整构建并自检，全部通过后再原子替换现网目录：
# PyInstaller 失败时现网版本原样可用，不会出现“升级到一半程序没了”。
STAGE_ROOT = DIST_ROOT / "TabbitGuard.staging"
STAGING = STAGE_ROOT / "TabbitGuard"
BACKUP = DIST_ROOT / "TabbitGuard.old"
BUILD = ROOT / "build" / "pyinstaller"
ICO = ROOT / "assets" / "icons" / "app-icon.ico"

HIDDEN_IMPORTS = (
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "clr",
    "win32gui",
    "win32con",
    "win32ui",
    "PIL.ImageTk",
)

RUN_BAT = r"""@echo off
cd /d "%~dp0"
start "" "TabbitGuard.exe" --launch-browser
"""

GUIDE = """Tabbit Guard · 3 分钟上手
===========================

它做什么
  它只统计你“真的在看”的时间（浏览器在前台、有键鼠输入或媒体在播）。
  到点后的固定节奏：
    1) 看完先强制冷静休息 30 秒，浏览器被压到任务栏，期间没有“继续看”入口；
    2) 30 秒结束才可以选择“继续看 5 分钟”；
    3) 这 5 分钟用完，直接进入 10 分钟强制休息，浏览器继续最小化；
    4) 10 分钟结束也不会自动放开：浏览器仍然收着；
    5) 你再点开浏览器时，会立刻被压回去，并问“这次准备看多久？
       确认时长之后才允许打开/还原窗口，然后进入下一轮。
  每次启动也会先问一次“这次准备看多久”（30 分钟 / 1 小时 / 自定义 5–720 分钟）。
  全部本地运行，不联网。

第一次打开（不用装任何东西）
  1) 双击 run_guard.bat（或直接双击 TabbitGuard.exe）。
  2) 先弹出“这次准备看多久？”：选 30 分钟 / 1 小时，或填 5–720 分钟。
  3) 确认后才会拉起浏览器；同时右下角托盘出现一个小图标（守门员）。
  4) 面板顶部会写一行“自检：4/4 全部通过”。
     如果显示缺 WebView2，按提示打开那个网址装“常青版运行时”，装完再双击一次。
  5) 关掉面板不等于退出：程序继续待在托盘里。
  6) 入口界面右上角有“⚙ 设置”：可改节奏、计时口径、主题和界面背景，保存即生效。

打开浏览器（先选时长）
  · 桌面快捷方式 / 开始菜单指向：TabbitGuard.exe --launch-browser
  · 任务栏固定项不会跟随升级自动改；升级后请取消固定再重新固定一次。
  · 直接双击 TabbitGuard.exe（不带参数）等同于 --launch-browser。
  · 浏览器已经开着时，点入口会先问时长，再把窗口交给守门员接管计时。
  · 选完时长却处于退出冷却期：本次不会打开浏览器，冷却结束再点一次即可。
  · 守门员（托盘驻留的那个进程）起不来时，为了不让门禁形同虚设，这次不会打开
    浏览器，并会给出提示。想临时绕过守门员：**按住 Shift 再点入口**。

托盘右键菜单
  · 今日汇总 —— 今天看了多久、被打断几次、延长几次
  · 打开控制面板 —— 改间隔 / 应急缓冲 / 最小化是否计时 / 换背景
  · 立即打断一次 —— 想现在试一下效果
  · 选择背景图片 —— 选一张本地图，下次打断就用它
  · 导出诊断包 —— 出问题时生成一个 zip（配置先脱敏、只存本地、不上传），
                    面板底部也会显示文件存在哪
  · 退出程序 —— 必须先答完 3 个问题

想开机自启（我们不替你装，你自己决定）
  1) 右键 TabbitGuard.exe → 创建快捷方式；
  2) 右键快捷方式 → 属性 → 在“目标”末尾加一个空格和 --hidden
     （自启只驻留托盘，不弹密码窗、不打开浏览器）；
  3) 按 Win+R，输入 shell:startup 回车，把快捷方式拖进打开的文件夹；
  4) 下次登录会自动在托盘里启动。想取消就删掉那个快捷方式。

你的数据在哪
  %APPDATA%\\TabbitGuard\\
    events.jsonl      计时/打断/延长/答案等事件
    quiz\\YYYY-MM-DD.jsonl  当天三问与打断记录
    config.json       设置（删掉会回到默认值）
    logs\\guard.log   运行日志（自检结果也在这里）
  卸载：关掉托盘里的程序 → 删除本目录 → 删除上面的数据目录。

出问题先看这里
  · 托盘菜单第一行就是自检状态；
  · 日志：%APPDATA%\\TabbitGuard\\logs\\guard.log（搜索 selfcheck / overlay_fallback）；
  · 界面变成静态图：多半是缺 WebView2 运行时，装完重启本程序即可；
  · 要找人帮忙：托盘右键「导出诊断包…」→ 选目录（默认桌面）→ 得到一个 zip，
    里面有日志、脱敏配置、自检、系统与显示器信息、最近一次打断画面和一份 README.txt。
    它只存在你选的位置，不联网、不上传；你愿意发出去才会离开这台电脑。

第三方组件（均为开源，许可随附在许可说明里）
  pywebview (BSD-3)、pythonnet (MIT)、Pillow (MIT-CMU)、pystray (LGPL-3.0)、
  pywin32 (PSF)、站酷快乐体 ZCOOL KuaiLe (SIL OFL 1.1)、Python (PSF)。
"""

LICENSES = """Tabbit Guard 第三方组件与许可
===============================

本程序以开源组件拼装而成，分发时请保留本说明：
  Python 3.11                       PSF License
  pywebview 6.2.1                   BSD-3-Clause
  pythonnet 3.2.1 / clr_loader      MIT
  Pillow 11.3.0                     MIT-CMU
  pystray 0.19.5                    LGPL-3.0（动态调用，未修改源码）
  pywin32 311                       PSF License
  站酷快乐体 ZCOOL KuaiLe           SIL Open Font License 1.1（assets/fonts/OFL.txt）
"""

FORBIDDEN = ("tests", "tools", ".venv", "__pycache__", ".pytest_cache", "requirements.txt")


def _run(cmd: list[str], cwd: Path | None = None) -> int:
    print("$ " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    return subprocess.call(cmd, cwd=str(cwd or ROOT))


def _install_running() -> bool:
    """安装目录里的程序正在跑 → 文件被占用，删一半会留下坏目录，先挡住。"""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TabbitGuard.exe", "/FO", "CSV"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return False
    return any("TabbitGuard.exe" in line for line in out.splitlines()[1:])


def build(target: Path = STAGING) -> int:
    if not ICO.exists():
        print(f"缺图标：{ICO}")
        return 1
    if _install_running():
        print("安装目录里的 TabbitGuard.exe 正在运行（会被文件占用打断打包）。")
        print("请先退出守门员（托盘右键 → 关闭程序 → 答完三问），再重跑。")
        return 1
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    if target.parent.exists():
        shutil.rmtree(target.parent, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    if BUILD.exists():
        shutil.rmtree(BUILD, ignore_errors=True)
    BUILD.mkdir(parents=True, exist_ok=True)

    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
           "--onedir", "--windowed", "--name", "TabbitGuard",
           f"--icon={ICO}", f"--distpath={target.parent}", f"--workpath={BUILD}",
           f"--specpath={BUILD}"]
    for name in HIDDEN_IMPORTS:
        cmd += ["--hidden-import", name]
    cmd.append(str(ROOT / "run.py"))
    if _run(cmd) != 0:
        print("PyInstaller 失败")
        return 1
    exe = target / "TabbitGuard.exe"
    if not exe.exists():
        print(f"没找到产物：{exe}")
        return 1
    return 0


def stage(target: Path = STAGING) -> None:
    """把运行必需的东西摆到目录里；不放任何开发文件。"""
    shutil.copytree(ROOT / "assets", target / "assets", dirs_exist_ok=True)
    (target / "run_guard.bat").write_text(RUN_BAT, encoding="utf-8", newline="\r\n")
    (target / "使用说明.txt").write_text(GUIDE, encoding="utf-8-sig", newline="\r\n")
    (target / "第三方组件与许可.txt").write_text(LICENSES, encoding="utf-8-sig", newline="\r\n")


def verify_layout(target: Path = STAGING) -> bool:
    """分发目录不该出现开发文件；关键文件必须齐。"""
    ok = True
    for name in ("TabbitGuard.exe", "run_guard.bat", "使用说明.txt",
                 "assets/guard-screen.html", "assets/icons/app-icon.ico",
                 "assets/fonts/ZCOOLKuaiLe-Regular.ttf"):
        if not (target / name).exists():
            print(f"[layout] 缺文件：{name}")
            ok = False
    bad = [p for p in target.rglob("*") if p.name in FORBIDDEN]
    if bad:
        print(f"[layout] 混入开发文件：{bad[:5]}")
        ok = False
    py_files = [p for p in target.rglob("*.py") if "_internal" not in p.parts]
    if py_files:
        print(f"[layout] 源码外露：{py_files[:5]}")
        ok = False
    exe_bytes = (target / "TabbitGuard.exe").stat().st_size
    total = sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
    print(f"[layout] exe {exe_bytes / 1024 / 1024:.1f} MB，整个目录 {total / 1024 / 1024:.1f} MB")
    return ok


def selftest(target: Path = STAGING) -> bool:
    """用分发目录里的 exe 跑自检 + 离屏渲染，证明脱离 .venv 也能启动。"""
    tmp = Path(tempfile.mkdtemp(prefix="tabbit-guard-dist-"))
    try:
        data = tmp / "data"
        exe = target / "TabbitGuard.exe"
        t0 = time.monotonic()
        proc = subprocess.run([str(exe), "--data-dir", str(data), "--selfcheck"],
                              cwd=str(target), capture_output=True, text=True, timeout=150,
                              encoding="utf-8", errors="replace")
        log = data / "events.jsonl"
        report = {}
        if log.exists():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    evt = json.loads(line)
                except Exception:
                    continue
                if evt.get("type") == "selfcheck":
                    report = evt
        png = tmp / "preview.png"
        proc2 = subprocess.run([str(exe), "--data-dir", str(data), "--preview", str(png)],
                               cwd=str(target), capture_output=True, text=True, timeout=90,
                               encoding="utf-8", errors="replace")
        png_ok = png.exists() and png.stat().st_size > 10_000
        print(f"[selftest] --selfcheck 退出码 {proc.returncode}，{report.get('summary', '无记录')}")
        print(f"[selftest] exe_mtime={report.get('exe_mtime')} exe_sha8={report.get('exe_sha8')} "
              f"html_build={report.get('html_build')} render_ok={report.get('render_ok')}")
        for item in report.get("items", []):
            print(f"  - {item.get('key')}: {'OK' if item.get('ok') else 'MISS'} "
                  f"[{item.get('code') or '-'}] {item.get('detail')}")
        print(f"[selftest] --preview 退出码 {proc2.returncode}，PNG "
              f"{png.stat().st_size if png.exists() else 0} 字节，用时 {time.monotonic() - t0:.1f}s")
        if proc.returncode not in (0, 2):
            print((proc.stdout or "")[-800:], (proc.stderr or "")[-800:])
        # 绿的硬条件：自检整体通过 + 真渲染两种尺寸都通过 + 预览图 + 报告里的 exe 指纹与产物一致
        exe_mtime = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(exe.stat().st_mtime))
        return (bool(report.get("ok")) and report.get("render_ok") is not False
                and report.get("exe_mtime") == exe_mtime and png_ok and proc2.returncode == 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def publish(target: Path = STAGING) -> bool:
    """把自检通过的分发目录原子替换到安装位置；失败则回滚。"""
    if not (target / "TabbitGuard.exe").exists():
        print("[publish] 暂存目录没有 exe，拒绝替换")
        return False
    if BACKUP.exists():
        shutil.rmtree(BACKUP, ignore_errors=True)
    moved_old = False
    try:
        if DIST.exists():
            DIST.rename(BACKUP)
            moved_old = True
        target.rename(DIST)
    except OSError as exc:
        print(f"[publish] 替换失败：{type(exc).__name__}: {exc}")
        if moved_old and not DIST.exists() and BACKUP.exists():
            try:
                BACKUP.rename(DIST)
                print("[publish] 已回滚到上一版")
            except OSError as exc2:
                print(f"[publish] 回滚也失败，请手动把 {BACKUP} 改回 {DIST}：{exc2}")
        return False
    if BACKUP.exists():
        shutil.rmtree(BACKUP, ignore_errors=True)
    # 清掉空的暂存根目录
    try:
        target.parent.rmdir()
    except OSError:
        pass
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-selftest", action="store_true")
    args = ap.parse_args(argv)
    if build() != 0:
        return 1
    stage()
    if not verify_layout():
        return 1
    if not args.no_selftest and not selftest():
        print("分发目录自检失败")
        return 1
    if not publish():
        return 1
    print(f"\n完成：{DIST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
