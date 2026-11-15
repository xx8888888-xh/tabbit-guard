"""入口包装（强制层）：先验密码，再确认守门员活着，最后才放开浏览器。

- 入口层不扫描、不枚举、不终止任何进程，所以不可能误杀浏览器子进程。
- **没有“浏览器已开就只置前”的免密路径**：不管浏览器有没有窗口，密码窗都要过。
- 守门员判活看心跳（控制通道 status 里的 `app.tick_age_ms`），不看“进程在不在”：
  心跳超过 HEARTBEAT_MAX_MS 没更新就视为不活，拉起 `--hidden` 等心跳；
  拉起后 GUARD_START_TIMEOUT 秒仍无心跳 → 明确提示并放弃（fail-closed），不会一动不动地干等。
- 浏览器已经有窗口时不新开、也不关闭，只推到后台（最小化），由守门员接管计时。
- 按住 Shift 启动 = 降级路：只做密码校验、直接放开浏览器，**不启动守门员**；这条路径同样要验密码。
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import clock, launcher
from .cooldown import cooldown_view, resume_text
from .config import load_config, save_config
from .gate_store import is_configured, save_password, verify as verify_password
from .ipc import ControlServer, send_command
from .paths import gate_path, is_frozen
from .store import Store

DETACHED = 0x00000008
NO_WINDOW = 0x08000000
CREATE_NEW_GROUP = 0x00000200
AUTH_INSTANCE = "auth_instance.json"
AUTH_PORT_START = 47840
TTL_SEC = 120.0

# 主循环每 500ms tick 一次；5 秒没刷新心跳就按“进程在、人已死”处理。
HEARTBEAT_MAX_MS = 5000
# 控制通道能应答但心跳旧：先给冷启动/建层的宽限，再判定不活。
HEARTBEAT_GRACE_SEC = 3.0
# 拉起后等心跳的硬上限；到点就提示，不再无限等待。
GUARD_START_TIMEOUT = 20.0
# 端口槽位并发锁：同一时刻只允许一个入口 Popen，其余入口只等心跳复用。
LAUNCH_LOCK_NAME = "guard_launch.lock"
LAUNCH_LOCK_TTL_SEC = 30.0


def _root() -> Path:
    return Path(__file__).resolve().parents[1]


def _status(data_dir: Path, timeout: float = 0.8) -> dict | None:
    st = send_command(data_dir, {"cmd": "status"}, timeout=timeout)
    return st if isinstance(st, dict) else None


def guard_health(data_dir: Path, *, grace: float = 0.0) -> tuple[bool, str]:
    """用心跳判活：返回 (是否活着, 说明)。

    只看 `app.tick_age_ms`（主线程最近一次 tick 距今多少毫秒），
    进程在不在、pid 有没有都不作为依据——进程活着但主线程停摆同样算“不活”。
    """
    st = _status(data_dir)
    if st is None:
        return False, "no_response"
    app = st.get("app") or {}
    if not bool(app.get("running", True)):
        return False, "stopped"
    age = app.get("tick_age_ms")
    try:
        age = int(age)
    except (TypeError, ValueError):
        return False, "no_tick_age_ms"
    if age <= HEARTBEAT_MAX_MS:
        return True, f"tick_age_ms={age}"
    if grace > 0:
        deadline = time.monotonic() + float(grace)
        while time.monotonic() < deadline:
            time.sleep(0.25)
            st = _status(data_dir, timeout=0.4)
            if st is None:
                return False, "no_response"
            app = st.get("app") or {}
            if not bool(app.get("running", True)):
                return False, "stopped"
            try:
                age = int(app.get("tick_age_ms"))
            except (TypeError, ValueError):
                return False, "no_tick_age_ms"
            if age <= HEARTBEAT_MAX_MS:
                return True, f"tick_age_ms={age}"
    return False, f"stale_heartbeat={age}ms"


def acquire_launch_lock(data_dir: Path) -> bool:
    """端口槽位并发锁：O_CREAT|O_EXCL，30 秒过期。

    抢不到的入口**不许 Popen**，只能等心跳并复用；否则两个入口各起一个，
    后起的会覆盖 instance.json，先起的成孤儿继续计时（双倍打断）。
    """
    path = Path(data_dir) / LAUNCH_LOCK_NAME
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            age = 0.0
        if age <= LAUNCH_LOCK_TTL_SEC:
            return False
        try:
            path.unlink()
        except OSError:
            return False
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return False
    except OSError:
        return False
    try:
        os.write(fd, f"{os.getpid()} {time.time():.0f}".encode("ascii"))
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return True


def release_launch_lock(data_dir: Path) -> None:
    try:
        (Path(data_dir) / LAUNCH_LOCK_NAME).unlink()
    except OSError:
        pass


class _StartupWait:
    """拉起守门员时的轻量等待窗：2 秒后才出现（避免一闪而过），成功/失败都会关掉。"""

    def __init__(self) -> None:
        self._win = None
        self._label = None
        self.closed = False

    def __call__(self, elapsed: float) -> None:
        if self.closed:
            return
        if self._win is None:
            if elapsed < 2.0:
                return
            try:
                self._build()
            except Exception:
                self.closed = True
                return
        try:
            self._label.configure(text=f"正在启动守门员… 已等待 {int(elapsed)} 秒")
            self._win.update()
        except Exception:
            self.closed = True

    def _build(self) -> None:
        import tkinter as tk

        win = tk.Tk()
        win.title("Tabbit Guard")
        try:
            win.attributes("-topmost", False)
        except Exception:
            pass
        win.resizable(False, False)
        win.configure(bg="#FFF8F1")
        width, height = 420, 110
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"{width}x{height}+{(sw - width) // 2}+{(sh - height) // 2}")
        tk.Label(win, text="正在启动守门员…", font=("Microsoft YaHei UI", 11, "bold"),
                 bg="#FFF8F1", fg="#3F3733").pack(pady=(18, 4))
        self._label = tk.Label(win, text="第 1 秒", font=("Microsoft YaHei UI", 9),
                               bg="#FFF8F1", fg="#8D7C74")
        self._label.pack()
        win.update()
        self._win = win

    def close(self) -> None:
        self.closed = True
        win, self._win = self._win, None
        self._label = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass


def ensure_guard(data_dir: Path, timeout: float = GUARD_START_TIMEOUT, progress=None,
                 *, keep_cooldown: bool = False) -> tuple[bool, str]:
    """守门员就绪：心跳健康就复用；不健康就拉起 --hidden 并等心跳（不是等端口）。

    `keep_cooldown=True` 时给新进程加 `--keep-cooldown`：入口在退出冷却期里拉起守门员时，
    不能让它顺手把冷却标记清掉（否则点两次快捷方式就等于绕过冷却）。
    """
    alive, detail = guard_health(data_dir, grace=HEARTBEAT_GRACE_SEC)
    if alive:
        return True, "already_running"

    if _status(data_dir) is not None:
        # 控制通道还应答，但主线程心跳停摆：再起一个也会被单实例逻辑挡回去，
        # 直接按“超时兜底”报失败，交给用户/用户重试，绝不冻住入口。
        return False, f"守门员心跳停摆（{detail}）"

    started = time.monotonic()
    deadline = started + float(timeout)
    if not acquire_launch_lock(data_dir):
        # 另一个入口正在拉守门员：只等心跳并复用，绝不第二个 Popen（会产生孤儿实例）
        while time.monotonic() < deadline:
            if progress is not None:
                progress(time.monotonic() - started)
            alive, detail = guard_health(data_dir)
            if alive:
                return True, "peer_started"
            time.sleep(0.25)
        return False, f"另一个入口正在启动守门员，但 {float(timeout):g} 秒内没有心跳（{detail}）"

    try:
        # 抢到锁后再确认一次：对方可能在后半秒内已经拉起来了
        alive, detail = guard_health(data_dir)
        if alive:
            return True, "already_running"
        if is_frozen():
            cmd = [sys.executable, "--hidden", "--data-dir", str(data_dir)]
            cwd = str(Path(sys.executable).resolve().parent)
        else:
            cmd = [sys.executable, str(_root() / "run.py"), "--hidden", "--data-dir", str(data_dir)]
            cwd = str(_root())
        if keep_cooldown:
            cmd.append("--keep-cooldown")
        try:
            subprocess.Popen(cmd, cwd=cwd, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=DETACHED | CREATE_NEW_GROUP | NO_WINDOW)
        except Exception as exc:
            return False, f"拉起失败：{type(exc).__name__}: {exc}"

        while time.monotonic() < deadline:
            if progress is not None:
                progress(time.monotonic() - started)
            alive, detail = guard_health(data_dir)
            if alive:
                return True, "started"
            time.sleep(0.25)
        return False, f"守门员启动后 {float(timeout):g} 秒内没有心跳（{detail}）"
    finally:
        release_launch_lock(data_dir)


def _error_dialog(title: str, text: str) -> None:
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        messagebox.showerror(title, text, parent=root)
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def _info_dialog(title: str, text: str) -> None:
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        messagebox.showinfo(title, text, parent=root)
    finally:
        try:
            root.destroy()
        except Exception:
            pass


_REASON_TEXT = {
    "quota_exhausted": "今日额度用完",
    "user_ended": "用户主动结束",
    "temporary": "临时退出",
    "developer": "开发者退出",
}

# 守门员启动失败时，把上次被闸门挡下的自检项带给用户（只读标记，不含密码）
SELFCHECK_FAILURE_NAME = "selfcheck_failed.json"


def selfcheck_failure_note(data_dir: Path) -> str:
    """读取 `selfcheck_failed.json`，拼成弹框里的一段；没有/读不了就返回空串。"""
    try:
        data = json.loads((Path(data_dir) / SELFCHECK_FAILURE_NAME).read_text(encoding="utf-8"))
    except Exception:
        return ""
    items = data.get("items") or []
    if not items:
        return ""
    lines = [f"上次启动自检未通过：{data.get('summary') or '有失败项'}（{data.get('code') or '-'}）"]
    for it in items[:6]:
        detail = str(it.get("detail") or "").strip()
        hint = str(it.get("hint") or "").strip()
        row = f"  · {it.get('label') or it.get('key')}：{detail}"
        if hint:
            row += f"\n    {hint}"
        lines.append(row)
    return "\n".join(lines)


def _ask_browser() -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        path = filedialog.askopenfilename(title="选择 Tabbit Browser.exe",
                                          filetypes=[("可执行文件", "*.exe"), ("全部文件", "*.*")])
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return path or ""


def run_entry(data_dir: Path, *, test_mode: bool = False, degrade: bool = False) -> int:
    data_dir = Path(data_dir)
    store = Store(data_dir)
    cfg = load_config(store.config_path)
    if not store.config_path.exists():
        save_config(cfg, store.config_path)

    exe = launcher.find_browser_exe(cfg)
    if not exe:
        chosen = _ask_browser()
        if not chosen:
            store.log("gate_cancel", reason="no_browser_exe")
            return 0
        exe = chosen
        cfg.browser_exe = chosen
        save_config(cfg, store.config_path)

    gate = gate_path()
    mode = "unlock" if is_configured(gate) else "setup"
    commands: "queue.Queue" = queue.Queue()

    def _handle(cmd: dict) -> dict:
        box: dict = {}
        commands.put((cmd, box))
        deadline = time.monotonic() + 2.0
        while not box and time.monotonic() < deadline:
            time.sleep(0.01)
        return box or {"ok": False, "error": "timeout"}

    server = None
    if test_mode:
        server = ControlServer(_handle, data_dir, port_start=AUTH_PORT_START,
                               port_range=6, instance_name=AUTH_INSTANCE)
        server.start_server()

    note = ""
    if degrade:
        note = "降级模式（按住 Shift）：只校验密码，不启动守门员"
    t0 = time.monotonic()
    result = {"result": "cancel", "reason": "destroyed"}
    acl_info = None
    try:
        from .gate_ui import run_auth

        def _save(pw: str) -> dict:
            return save_password(pw, gate)

        result = run_auth(
            mode=mode,
            verify=lambda pw: verify_password(pw, gate)[0],
            save=_save,
            commands=commands,
            guard_note=note,
        )
        acl_info = (result or {}).get("acl")
    except Exception:
        store.log("gate_error", detail=traceback.format_exc(limit=2)[-400:])
        return 4
    finally:
        if server is not None:
            server.stop()

    if result.get("result") != "ok":
        store.log("gate_cancel", reason=result.get("reason") or "cancel")
        return 0

    dur_ms = int((time.monotonic() - t0) * 1000)
    store.log("gate_ok", duration_ms=dur_ms, mode=result.get("mode") or mode)
    if acl_info:
        store.log("gate_store", acl_ok=bool(acl_info.get("ok")), acl_detail=acl_info.get("detail"),
                  bytes=acl_info.get("bytes"))
        if not acl_info.get("ok"):
            store.log("gate_store_acl_failed", detail=acl_info.get("detail"),
                      raw=str(acl_info.get("raw"))[:200])

    if degrade:
        try:
            if launcher.foreground(cfg):
                store.log("gate_launch", exe=exe, mode="password_only_foreground")
                return 0
            launcher.launch(exe)
        except Exception as exc:
            store.log("gate_launch_failed", exe=exe, reason=f"{type(exc).__name__}: {exc}")
            _error_dialog("浏览器没有打开", f"拉起失败：{exc}\n\n可以直接双击浏览器，或改用桌面快捷方式。")
            return 3
        store.log("gate_launch", exe=exe, mode="password_only")
        return 0

    # 密码已经过了，才允许看“守门员在不在/要不要拉起”（顺序不可前移）
    alive, _detail = guard_health(data_dir)
    view = cooldown_view(store.load_state() or {}, clock.wall_now())
    if view["active"]:
        # 冷却期不放行浏览器，但守门员后台必须还在：不在就拉起来。
        # 拉起时带 --keep-cooldown，守门员不会顺手清掉退出标记，否则点两次就绕过冷却了。
        # 注意：守门员被我们拉起后仍处于冷却，所以这里不能按“活着就放行”处理。
        reason_text = _REASON_TEXT.get(view["reason"], view["reason"] or "未知")
        resume = resume_text(view["until"])
        if alive:
            store.log("gate_quit_hold", reason=view["reason"], source="entry",
                      until=view["until"], resume=resume,
                      guard_started=True, detail="already_running")
            _info_dialog(
                "守门员正在冷却",
                f"上次退出原因：{reason_text}。\n"
                f"守门员正在后台盯着，冷却会在 {resume} 结束，本次没有打开浏览器。\n\n"
                "冷却期内快捷方式不会静默放行；到点后再点一次即可。\n"
                "日志：%APPDATA%\\TabbitGuard\\logs\\guard.log",
            )
            return 3
        wait_ui = _StartupWait()
        try:
            ok, why = ensure_guard(data_dir, progress=wait_ui, keep_cooldown=True)
        finally:
            wait_ui.close()
        store.log("gate_quit_hold", reason=view["reason"], source="entry",
                  until=view["until"], resume=resume,
                  guard_started=bool(ok), detail=why)
        if ok:
            _info_dialog(
                "守门员正在冷却",
                f"上次退出原因：{reason_text}。\n"
                f"守门员已在后台重新拉起，冷却会在 {resume} 结束，本次没有打开浏览器。\n\n"
                "冷却期内快捷方式不会静默放行；到点后再点一次即可。\n"
                "日志：%APPDATA%\\TabbitGuard\\logs\\guard.log",
            )
        else:
            _error_dialog(
                "守门员正在冷却，而且没起来",
                f"上次退出原因：{reason_text}，冷却到 {resume}，本次没有打开浏览器。\n"
                f"同时也没能把守门员拉起来：{why}\n\n"
                "稍等几秒再点一次快捷方式即可（会再尝试拉起守门员）。\n"
                "日志：%APPDATA%\\TabbitGuard\\logs\\guard.log",
            )
        return 3

    wait_ui = _StartupWait()
    try:
        ok, why = ensure_guard(data_dir, progress=wait_ui)
    finally:
        wait_ui.close()
    if not ok:
        note = selfcheck_failure_note(data_dir)
        store.log("gate_guard_fail", reason=why, source="entry",
                  selfcheck_note=bool(note))
        _error_dialog(
            "守门员没有起来，浏览器没有打开",
            "为了不让你绕过守门员裸开浏览器，这次启动已放弃。\n\n"
            "可以这样继续：\n"
            "  1) 稍等几秒再点一次快捷方式（刚登录时守门员可能还在冷启动）；\n"
            "  2) 或者按住 Shift 再点快捷方式：只校验密码，直接打开浏览器（不启动守门员）。\n\n"
            f"原因：{why}\n"
            + (f"\n{note}\n" if note else "")
            + "日志：%APPDATA%\\TabbitGuard\\logs\\guard.log",
        )
        return 3

    store.log("gate_guard_ready", detail=why)
    send_command(data_dir, {"cmd": "auth_unlock", "exe": exe, "ttl": TTL_SEC}, timeout=0.8)

    # 浏览器已经有窗口：推到后台（最小化）但不关闭，交给守门员接管计时；不再免密置前。
    try:
        moved = launcher.minimize(cfg)
    except Exception:
        moved = 0
    if moved:
        store.log("gate_launch", exe=exe, mode="guard_existing", minimized=moved)
        return 0

    try:
        launcher.launch(exe)
    except Exception as exc:
        store.log("gate_launch_failed", exe=exe, reason=f"{type(exc).__name__}: {exc}")
        _error_dialog("浏览器没有打开", f"拉起失败：{exc}")
        return 3
    store.log("gate_launch", exe=exe, mode="guard")
    return 0
