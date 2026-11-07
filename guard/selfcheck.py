"""首次运行自检：只看环境和自家资源，不改系统、不装东西、不弹窗。

四项：WebView2 运行时 / 字体 / 数据目录可写 / 打断界面 HTML。
缺什么就返回一句人话（给日志和托盘看），调用方负责不抛异常栈。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

WEBVIEW2_URL = "https://developer.microsoft.com/microsoft-edge/webview2/"
GUARD_VERSION_RE = re.compile(r'data-guard-version="([^"]+)"')
GUARD_MANIFEST_NAME = "guard-screen.manifest.json"


def _guard_version(text: str) -> str:
    match = GUARD_VERSION_RE.search(text)
    return match.group(1) if match else ""


def _manifest_state(html_path: Path, size: int) -> tuple[bool | None, str]:
    """界面文件与随附清单是否同一份。None = 清单缺失，无法比对（不算失败）。"""
    manifest_path = html_path.with_name(GUARD_MANIFEST_NAME)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "未随附清单，无法比对"
    except (OSError, json.JSONDecodeError):
        return None, "清单读不了，无法比对"
    digest = hashlib.sha256(html_path.read_bytes()).hexdigest()
    if manifest.get("sha256") == digest and manifest.get("bytes") == size:
        return True, "与清单一致"
    return False, "与清单不一致"


def _item(key: str, label: str, ok: bool, detail: str, hint: str = "") -> dict:
    return {"key": key, "label": label, "ok": bool(ok), "detail": detail, "hint": hint}


def _check_webview2(cfg) -> dict:
    from .ui.web_overlay import webview2_version

    ver = webview2_version()
    if ver:
        return _item("webview2", "WebView2 运行时", True, f"已安装 {ver}")
    if getattr(cfg, "overlay_backend", "web") != "web":
        return _item("webview2", "WebView2 运行时", True, "已设置用 tk 静态界面，不依赖它")
    return _item(
        "webview2", "WebView2 运行时", False, "未检测到",
        f"这台电脑缺 WebView2 运行时：打开 {WEBVIEW2_URL} 下载“常青版运行时”装一下"
        "（装完重启本程序）。现在会先用静态兜底界面，打断和三个问题仍然有效。")


def _check_font() -> dict:
    from .paths import ASSETS_DIR, font_path

    path = Path(font_path())
    if not path.is_file():
        return _item(
            "font", "中文字体", False, f"找不到 {path}",
            "缺少中文字体，界面上的中文会变成方块；把 assets\\fonts\\ZCOOLKuaiLe-Regular.ttf "
            "放回程序目录后重启。")
    try:
        from PIL import ImageFont

        font = ImageFont.truetype(str(path), 32)
        family = ""
        try:
            family = str(font.getname()[0])
        except Exception:
            pass
        font.getbbox("中文测试")
        bundled = ASSETS_DIR / "fonts" / "ZCOOLKuaiLe-Regular.ttf"
        detail = f"{family or path.name}（{path.stat().st_size // 1024} KB"
        detail += "，内置" if path == bundled else "，系统兜底"
        detail += "）"
        return _item("font", "中文字体", True, detail)
    except Exception as exc:
        return _item(
            "font", "中文字体", False, f"字体文件读不了：{type(exc).__name__}",
            "字体文件损坏；把 assets\\fonts 整个目录重新拷一份，或让系统装上“微软雅黑”。")


def _check_writable(store) -> dict:
    probe = Path(store.dir) / ".selfcheck-write-test"
    try:
        probe.write_text("ok", encoding="utf-8")
        back = probe.read_text(encoding="utf-8")
        probe.unlink()
        if back != "ok":
            raise OSError("回读内容不一致")
        return _item("config", "配置目录可写", True, str(store.dir))
    except Exception as exc:
        try:
            probe.unlink()
        except OSError:
            pass
        return _item(
            "config", "配置目录可写", False, f"{store.dir}（{type(exc).__name__}）",
            f"数据目录写不进去（{store.dir}）。可能是权限或安全软件拦截；"
            "换一个有写权限的账号/目录，或让安全软件放行本程序。")


def _check_html() -> dict:
    from .ui.web_overlay import MIN_HTML_BYTES, html_problem, resolve_html

    path = Path(resolve_html())
    problem = html_problem(path)
    if not problem:
        size = path.stat().st_size
        text = path.read_text(encoding="utf-8", errors="replace")
        version = _guard_version(text) or "未知"
        matched, state = _manifest_state(path, size)
        detail = f"{path.name} {size:,} 字节，界面版本 {version}，{state}"
        if matched is False:
            return _item("html", "打断界面文件", False, detail,
                         "界面文件和随附清单不是同一份（可能只拷了一半）；"
                         "重新拷贝 assets\\guard-screen.html 和 assets\\guard-screen.manifest.json。")
        return _item("html", "打断界面文件", True, detail)
    if not path.is_file():
        hint = "打断界面文件 assets\\guard-screen.html 不见了；把分发目录里的 assets 整个拷回来再启动。"
    elif "体积" in problem:
        hint = (f"打断界面文件太小（应 ≥ {MIN_HTML_BYTES:,} 字节），多半是拷贝不全；"
                "重新拷一份 assets\\guard-screen.html。")
    else:
        hint = "打断界面文件内容缺关键标记（window.GuardScreen / #screen）；重新拷一份完整的 assets 目录。"
    return _item("html", "打断界面文件", False, problem, hint)


def run_selfcheck(cfg, store) -> dict:
    """返回 {ok, passed, total, summary, items}；任何异常都收敛成一条失败项，不抛栈。"""
    started = time.monotonic()
    items: list[dict] = []
    for fn in (lambda: _check_webview2(cfg), _check_font, lambda: _check_writable(store), _check_html):
        try:
            items.append(fn())
        except Exception as exc:
            items.append(_item("unknown", "自检项", False,
                               f"{type(exc).__name__}: {exc}", "这一项检查自己出错了，细节见日志。"))
    total = len(items)
    passed = sum(1 for it in items if it["ok"])
    failed = [it for it in items if not it["ok"]]
    if failed:
        first = failed[0]
        summary = f"{passed}/{total} 通过，{first['label']}有问题"
    else:
        summary = f"{total}/{total} 全部通过"
    return {
        "ok": not failed,
        "passed": passed,
        "total": total,
        "summary": summary,
        "items": items,
        "seconds": round(time.monotonic() - started, 3),
        "dir": str(store.dir),
        "python": sys_version(),
    }


def sys_version() -> str:
    import sys

    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
