"""导出诊断包：把一个本地 zip 交给用户去反馈问题。

只读本地文件、不联网、不上传。任何一项读不到都不影响整体，缺项写进 zip 里的 README.txt。
配置先脱敏：命名字段（token/secret/password/...）整键剔除，路径类字段保留。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import time
import zipfile
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from .store import Store, local_date

SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"credential|cookie|authorization|auth[_-]?token|bearer|session[_-]?id|signature)",
    re.IGNORECASE,
)

REQUIRED_ITEMS = ("README.txt", "config.sanitized.json", "selfcheck.json",
                  "ui-version.json", "system.json")


def desktop_dir() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    desktop = home / "Desktop"
    return desktop if desktop.is_dir() else home


def sanitize_config(data: dict) -> tuple[dict, list[str]]:
    """递归剔除敏感键；返回 (清洗后的数据, 被剔除的键路径)。"""
    removed: list[str] = []

    def walk(node, prefix: str):
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                path = f"{prefix}.{k}" if prefix else str(k)
                if SENSITIVE_KEY_RE.search(str(k)):
                    removed.append(path)
                    continue
                out[k] = walk(v, path)
            return out
        if isinstance(node, list):
            return [walk(v, f"{prefix}[{i}]") for i, v in enumerate(node)]
        return node

    return walk(data, ""), removed


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _config_payload(store: Store, cfg) -> tuple[dict, list[str], str | None]:
    if store.config_path.exists():
        try:
            raw = _read_json(store.config_path)
            if isinstance(raw, dict):
                clean, removed = sanitize_config(raw)
                return clean, removed, None
        except Exception as exc:
            problem = f"config.json 读取失败（{type(exc).__name__}），已用运行时默认值"
        else:
            problem = None
    else:
        problem = "config.json 还不存在（首次运行尚未保存）"
    clean, removed = sanitize_config(asdict(cfg))
    return clean, removed, problem


def _events_payload(path: Path, days: int, now: float) -> tuple[str | None, str | None]:
    if not path.exists():
        return None, "events.jsonl 还不存在（程序还没写过事件）"
    cutoff = (datetime.fromtimestamp(now) - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    kept: list[dict] = []
    bad = 0
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                bad += 1
                continue
            if str(evt.get("date", "")) >= cutoff:
                kept.append(evt)
    except Exception as exc:
        return None, f"events.jsonl 读取失败（{type(exc).__name__}）"
    text = "\n".join(json.dumps(e, ensure_ascii=False) for e in kept)
    note = f"最近 {days} 天，{len(kept)} 条"
    if bad:
        note += f"，另有 {bad} 行损坏已跳过"
    return text, note


def _ui_payload() -> tuple[dict, str | None]:
    from .paths import ASSETS_DIR

    html = ASSETS_DIR / "guard-screen.html"
    manifest_path = ASSETS_DIR / "guard-screen.manifest.json"
    info: dict = {"html_path": str(html), "exists": html.exists()}
    problem = None
    if html.exists():
        data = html.read_bytes()
        info["bytes"] = len(data)
        info["sha256"] = hashlib.sha256(data).hexdigest()
    else:
        problem = "assets\\guard-screen.html 不存在"
    try:
        manifest = _read_json(manifest_path)
        info["version"] = manifest.get("version")
        info["build"] = manifest.get("build")
        info["manifest_sha256"] = manifest.get("sha256")
        info["manifest_matches"] = (
            manifest.get("sha256") == info.get("sha256")
            and manifest.get("bytes") == info.get("bytes")
        )
    except Exception as exc:
        info["version"] = None
        info["manifest_matches"] = None
        problem = problem or f"界面清单读取失败（{type(exc).__name__}）"
    return info, problem


def _system_payload(cfg) -> dict:
    from .paths import ASSETS_DIR, app_root, is_frozen
    from .ui.web_overlay import webview2_version

    try:
        from .winutil import monitors, virtual_screen

        mons = monitors()
        vs = virtual_screen()
    except Exception as exc:
        mons, vs = [], None
        monitors_error = f"{type(exc).__name__}: {exc}"
    else:
        monitors_error = None
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "windows": {
            "platform": platform.platform(),
            "release": platform.release(),
            "version": platform.version(),
            "win32_ver": platform.win32_ver(),
            "machine": platform.machine(),
        },
        "python": sys.version.split()[0],
        "frozen": is_frozen(),
        "exe": sys.executable,
        "app_root": str(app_root()),
        "assets_dir": str(ASSETS_DIR),
        "webview2": webview2_version() or None,
        "displays": {
            "count": len(mons),
            "virtual_screen": list(vs) if vs else None,
            "monitors": mons,
            "error": monitors_error,
        },
        "config_runtime": {
            "overlay_backend": cfg.overlay_backend,
            "overlay_monitor": cfg.overlay_monitor,
            "interval_min": cfg.interval_min,
            "grace_min": cfg.grace_min,
            "time_scale": cfg.time_scale,
            "process_names": list(cfg.process_names),
            "window_classes": list(cfg.window_classes),
        },
    }
    return payload


def capture_window(hwnd: int, dest: Path, max_width: int = 1280) -> tuple[Path, int]:
    """抓“我们自己的”打断层画面，存成 PNG（诊断包取证用）。

    WebView2 是硬件合成，ImageGrab 只能抓到黑屏/旧帧，所以走 PrintWindow(PW_RENDERFULLCONTENT)。
    只截这个窗口（程序自己的全屏层），不含用户屏幕上的其它内容。
    """
    import ctypes

    import win32gui
    import win32ui
    from PIL import Image

    hwnd = int(hwnd)
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = int(right - left), int(bottom - top)
    if w <= 0 or h <= 0:
        raise ValueError(f"窗口尺寸无效：{w}x{h}")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    hdc = win32gui.GetWindowDC(hwnd)
    mfc = None
    save = None
    bmp = None
    try:
        mfc = win32ui.CreateDCFromHandle(hdc)
        save = mfc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc, w, h)
        save.SelectObject(bmp)
        ctypes.windll.user32.PrintWindow(hwnd, save.GetSafeHdc(), 2)  # 2 = PW_RENDERFULLCONTENT
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1)
        if img.width > max_width:
            ratio = max_width / float(img.width)
            img = img.resize((max_width, max(1, int(img.height * ratio))), Image.LANCZOS)
        img.save(dest, format="PNG", compress_level=6)
    finally:
        if bmp is not None:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
        if save is not None:
            try:
                save.DeleteDC()
            except Exception:
                pass
        if mfc is not None:
            try:
                mfc.DeleteDC()
            except Exception:
                pass
        try:
            win32gui.ReleaseDC(hwnd, hdc)
        except Exception:
            pass
    return dest, dest.stat().st_size


def _find_screenshot(store: Store) -> Path | None:
    cands: list[Path] = [store.dir / "last-interrupt.png", store.dir / "interrupt.png"]
    shot_dir = store.dir / "screenshots"
    if shot_dir.is_dir():
        cands += list(shot_dir.glob("*.png"))
    existing = [p for p in cands if p.is_file() and p.stat().st_size >= 1000]
    # >=1000：抓图是边算边写盘的，刚触发打断时可能读到 0 字节半成品
    return max(existing, key=lambda p: p.stat().st_mtime) if existing else None


def _readme(created: str, days: int, items: list[str], missing: list[str],
            removed: list[str], config_problem: str | None) -> str:
    lines = [
        "Tabbit Guard 诊断包",
        "===================",
        f"生成时间：{created}",
        "",
        "三句话说明：",
        "1) 这是 Tabbit Guard 在本机自动生成的排障资料包，只保存在你选择的目录，不会上传。",
        "2) 它是给维护者看的：用来复现和定位“没弹/黑屏/计时不对/退出异常”等问题。",
        f"3) 包内包含日志、最近 {days} 天的计时与打断事件、脱敏后的配置、自检结果、"
        "界面版本与哈希、系统与显示器信息，以及最近一次打断画面截图"
        "（只截程序自己的全屏层，不含你屏幕上的其它内容；没有就标注缺失）。",
        "",
        "包含的内容：",
    ]
    lines += [f"  - {name}" for name in items]
    if missing:
        lines += ["", "缺失的项（不影响本次导出，但排障时会少一份参考）："]
        lines += [f"  - {name}" for name in missing]
    lines += ["", "脱敏说明："]
    if removed:
        lines.append(f"  已剔除 {len(removed)} 个疑似凭据字段：" + "、".join(removed))
    else:
        lines.append("  配置文件里没有发现形如 token/secret/password/api_key 的字段。")
    if config_problem:
        lines.append(f"  注意：{config_problem}")
    lines += [
        "  文件路径（如背景图位置）保留原样，便于复现；令牌、密钥、Cookie 一律不打包。",
        "",
        "本程序不联网、不上传；这个 zip 只在你手动发给别人时才会离开本机。",
    ]
    return "\n".join(lines) + "\n"


def build_diagnostic_zip(*, store: Store, cfg, out_dir: Path | str,
                         selfcheck: dict | None = None, days: int = 7,
                         now: float | None = None, screenshot: Path | None = None) -> dict:
    """生成诊断 zip。返回 {path, bytes, items, missing, sanitized_removed, days}。"""
    now = time.time() if now is None else float(now)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S")
    path = out / f"TabbitGuard-diagnostics-{stamp}.zip"
    n = 1
    while path.exists():
        path = out / f"TabbitGuard-diagnostics-{stamp}-{n}.zip"
        n += 1

    items: list[str] = []
    missing: list[str] = []
    removed: list[str] = []
    entries: dict[str, bytes | str] = {}

    # 1) 日志（含滚动备份），读不到只记缺失
    log_dir = store.dir / "logs"
    log_files = [log_dir / "guard.log"] + sorted(log_dir.glob("guard.log.*"))
    for log in log_files:
        if not log.is_file():
            continue
        try:
            entries[f"logs/{log.name}"] = log.read_bytes()
            items.append(f"logs/{log.name}（{log.stat().st_size:,} 字节）")
        except Exception as exc:
            missing.append(f"logs/{log.name}（读取失败：{type(exc).__name__}）")
    if not any(name.startswith("logs/") for name in entries):
        missing.append("logs/guard.log（程序还没写过日志）")

    # 2) 最近 N 天事件
    text, note = _events_payload(store.events_path, days, now)
    if text is not None:
        entries["events.jsonl"] = text
        items.append(f"events.jsonl（{note}）")
    else:
        missing.append(note or "events.jsonl")

    # 3) 配置（先脱敏）
    config, removed, config_problem = _config_payload(store, cfg)
    entries["config.sanitized.json"] = json.dumps(config, ensure_ascii=False, indent=2)
    items.append("config.sanitized.json（已脱敏）")
    if config_problem:
        missing.append(config_problem)

    # 4) 自检结果
    if selfcheck is None:
        try:
            from .selfcheck import run_selfcheck

            selfcheck = run_selfcheck(cfg, store)
        except Exception as exc:
            selfcheck = {"ok": False, "summary": f"自检本身失败：{type(exc).__name__}: {exc}", "items": []}
            missing.append("selfcheck（重新执行失败）")
    entries["selfcheck.json"] = json.dumps(selfcheck, ensure_ascii=False, indent=2)
    items.append(f"selfcheck.json（{selfcheck.get('summary', '无摘要')}）")

    # 5) 界面版本与哈希
    ui, ui_problem = _ui_payload()
    entries["ui-version.json"] = json.dumps(ui, ensure_ascii=False, indent=2)
    if ui_problem:
        missing.append(ui_problem)
    items.append(f"ui-version.json（版本 {ui.get('version') or '未知'}，"
                 f"{'哈希一致' if ui.get('manifest_matches') else '哈希待核'}）")

    # 6) 系统信息
    system = _system_payload(cfg)
    entries["system.json"] = json.dumps(system, ensure_ascii=False, indent=2)
    disp = system["displays"]
    items.append(f"system.json（{system['windows']['platform']}，显示器 {disp['count']} 块）")
    if disp.get("error"):
        missing.append(f"显示器信息读取失败：{disp['error']}")

    # 7) 最近一次打断截图（有就带，没有不报错）
    shot = screenshot if screenshot is not None else _find_screenshot(store)
    if shot and Path(shot).is_file():
        try:
            entries["screenshot-last-interrupt.png"] = Path(shot).read_bytes()
            items.append(f"screenshot-last-interrupt.png（{Path(shot).stat().st_size:,} 字节）")
        except Exception as exc:
            missing.append(f"最近一次打断截图（读取失败：{type(exc).__name__}）")
    else:
        missing.append("最近一次打断截图（还没打断过，或截图还没写完）")

    # 密码摘要（gate.dat）刻意不在诊断包内；即使有人把它塞进数据目录也拒绝打包
    dropped = [name for name in entries if Path(name).name.lower() == "gate.dat"]
    for name in dropped:
        entries.pop(name, None)
    if dropped:
        removed.append("gate.dat（密码摘要文件，不打包）")

    created = datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds")
    entries["README.txt"] = _readme(created, days, items, missing, removed, config_problem)

    try:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for name, data in entries.items():
                zf.writestr(name, data)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise

    return {
        "ok": True,
        "path": str(path),
        "bytes": path.stat().st_size,
        "items": list(entries.keys()),
        "missing": missing,
        "sanitized_removed": removed,
        "days": days,
    }
