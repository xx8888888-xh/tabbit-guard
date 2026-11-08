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


def _item(key: str, label: str, ok: bool, detail: str, hint: str = "", code: str = "") -> dict:
    return {"key": key, "label": label, "ok": bool(ok), "detail": detail, "hint": hint, "code": code}


STATIC_CODES = {
    "webview2": "SC_WEBVIEW2_MISSING",
    "font": "SC_FONT_FILE_BAD",
    "config": "SC_DATA_UNWRITABLE",
    "html": "SC_HTML_BAD",
}


def exe_fingerprint() -> dict:
    """自检要能证明「这一份 exe」：时间戳 + 短哈希 + 是否冻结 + 前端 build 标识。

    判定“绿”的硬条件：报告里的 exe_mtime 必须等于这次构建的时间，否则是旧包假绿。
    """
    import sys

    exe = Path(sys.executable).resolve()
    info = {"frozen": bool(getattr(sys, "frozen", False)), "exe_path": str(exe),
            "exe_mtime": "", "exe_sha8": ""}
    try:
        info["exe_mtime"] = time.strftime("%Y-%m-%dT%H:%M:%S",
                                          time.localtime(exe.stat().st_mtime))
        import hashlib

        digest = hashlib.sha256()
        with exe.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        info["exe_sha8"] = digest.hexdigest()[:8]
    except Exception:
        pass
    try:
        from .ui.web_overlay import resolve_html

        text = Path(resolve_html()).read_text(encoding="utf-8", errors="replace")
        info["html_build"] = _guard_version(text)
    except Exception:
        info["html_build"] = ""
    return info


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


def _check_render(cfg, store, env_info: dict) -> list[dict]:
    """真渲染自检：窗口 / 全屏两种尺寸各渲染一遍（缓存命中可跳过，键里含 exe 指纹）。"""
    if getattr(cfg, "overlay_backend", "web") != "web":
        return [_item("render", "渲染自检", True, "使用 tk 静态界面，不需要 WebView2 渲染自检")]

    from . import render_probe

    from .ui.web_overlay import webview2_version

    if not webview2_version():
        return [_item("render", "渲染自检", False, "WebView2 未安装，无法做真渲染自检",
                      "先装 WebView2 运行时；本次不弹主题界面，改用最小安全界面。",
                      "SC_WEBVIEW2_MISSING")]

    cache_path = Path(store.dir) / "render-selfcheck.json"
    cache_key = "|".join([env_info.get("exe_mtime", ""), env_info.get("exe_sha8", ""),
                          env_info.get("html_build", ""), webview2_version()])
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    modes = cache.get("modes") if isinstance(cache.get("modes"), dict) else {}

    items: list[dict] = []
    specs = (("render_window", "窗口模式渲染", render_probe.window_bounds()),
             ("render_fullscreen", "全屏模式渲染", render_probe.fullscreen_bounds()))
    for key, label, bounds in specs:
        hit = modes.get(key) or {}
        if hit.get("key") == cache_key and hit.get("ok"):
            items.append(_item(key, label, True, f"缓存命中：{hit.get('detail', '')}"))
            continue
        res = render_probe.probe(bounds)
        ok, code, detail = render_probe.judge(res, bounds)
        hint = "" if ok else (
            f"自检没通过（{code}）：本次不弹主题界面，改用最小安全界面（纯系统控件 + 系统字体）；"
            "失败码与证据已写进日志。")
        items.append(_item(key, label, ok, f"{code or 'OK'} · {detail}", hint, "" if ok else code))
        modes[key] = {"key": cache_key, "ok": ok, "code": code, "detail": detail}
    try:
        cache_path.write_text(json.dumps({"modes": modes}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return items


def run_selfcheck(cfg, store, render: bool = False) -> dict:
    """返回 {ok, passed, total, summary, items}；任何异常都收敛成一条失败项，不抛栈。

    render=True 时追加「窗口/全屏真渲染」两项（会短暂起两个宿主进程，约十几秒）；
    冻结版的启动流程必须带 render=True，因为编码/字库问题只有真渲染才看得见。
    """
    started = time.monotonic()
    env_info = exe_fingerprint()
    items: list[dict] = []
    for fn in (lambda: _check_webview2(cfg), _check_font, lambda: _check_writable(store), _check_html):
        try:
            it = fn()
            if not it["ok"] and not it.get("code"):
                it["code"] = STATIC_CODES.get(it["key"], "")
            items.append(it)
        except Exception as exc:
            items.append(_item("unknown", "自检项", False,
                               f"{type(exc).__name__}: {exc}", "这一项检查自己出错了，细节见日志。"))
    if render:
        try:
            items.extend(_check_render(cfg, store, env_info))
        except Exception as exc:
            items.append(_item("render", "渲染自检", False,
                               f"{type(exc).__name__}: {exc}", "渲染自检自己出错了，细节见日志。",
                               "SC_PROBE_ERROR"))

    total = len(items)
    passed = sum(1 for it in items if it["ok"])
    failed = [it for it in items if not it["ok"]]
    render_items = [it for it in items if str(it["key"]).startswith("render")]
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
        "code": failed[0].get("code", "") if failed else "",
        "render_ok": all(it["ok"] for it in render_items) if render_items else True,
        "seconds": round(time.monotonic() - started, 3),
        "dir": str(store.dir),
        "python": sys_version(),
        **env_info,
    }


def sys_version() -> str:
    import sys

    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
