"""WebView2（pywebview）全屏层宿主：独立进程，加载自包含 HTML。

协议同 qt_host：stdin 读 JSON 行命令，stdout 写 JSON 行事件。

  输入：{"cmd":"show","spec":{...}} / {"cmd":"update","spec":{...}} / {"cmd":"hide"}
        {"cmd":"click","key":"extend:3"} / {"cmd":"state"} / {"cmd":"info"} / {"cmd":"close"}
  输出：{"event":"ready","webview2":"..."} / {"event":"shown","hwnd":...}
        {"event":"action","key":"extend:3"} / {"event":"state","state":{...}} / {"event":"closed"}

界面事件 guard:extend{minutes} / guard:close / guard:timeup 由页面里的
window.pywebview.api.on_event 桥接回主程序；guard:close 在主程序里挂三问。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import io
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import webview


def profile_path() -> Path:
    """WebView2 的 profile 固定放在 LOCALAPPDATA，不再让 pywebview 在 %TEMP% 里随机建。

    旧实现（private_mode=True 又不给 storage_path）会让 pywebview 用
    `tempfile.TemporaryDirectory().name` 拼路径，而临时对象用完立刻被丢弃 →
    `%TEMP%\\tmpXXXX\\EBWebView` 永不回收。实测用户机器上累积了 397 个、约 4.67 GB。
    """
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return base / "TabbitGuard" / "webview"


def _sweep_legacy_profiles(limit: int = 80, max_seconds: float = 8.0) -> int:
    """清掉旧版本留在 %TEMP% 里的 tmpXXXX\\EBWebView（历史垃圾）。

    不误删别人正在用的 profile：先“改名”，Windows 对仍有打开句柄的目录改名会失败 →
    跳过；改名成功说明没人占用，才删除。全程后台线程，限时限量。
    """
    temp = Path(tempfile.gettempdir())
    now = time.time()
    deadline = time.monotonic() + max_seconds
    removed = 0
    try:
        for p in sorted(temp.glob("tmp*")):
            if removed >= limit or time.monotonic() > deadline:
                break
            try:
                if not (p / "EBWebView").is_dir():
                    continue
                if now - p.stat().st_mtime < 3600:
                    continue
                trash = p.with_name(f"{p.name}.trash-{int(now)}")
                p.rename(trash)
            except Exception:
                continue
            shutil.rmtree(trash, ignore_errors=True)
            removed += 1
    except Exception:
        pass
    return removed


def _is_utf8(stream) -> bool:
    if stream is None:
        return False
    enc = getattr(stream, "encoding", None)
    if not enc:
        return False
    return enc.lower().replace("-", "").replace("_", "") in ("utf8", "utf8bom", "utf8mb4")


def _ensure_utf8(stream, fd: int, mode: str, fallback):
    """强制以 UTF-8 接管 0/1/2 号句柄。

    冻结成无控制台 exe 后，Python 给 sys.stdin/stdout 挂的是**系统 ANSI 代码页**
    （简体中文机器上是 cp936/GBK）。中文 spec 从父进程按 UTF-8 写进管道，这里却按
    GBK 解，标题就变成「鍏堝仠…」这种 mojibake；而回写 stdout 时又按 GBK 编回，
    父进程按 UTF-8 解，两边正好抵消——所以任何「发过去再读回来比对」的校验都查不出来。
    这就是标题乱码的真因，必须在这里（注入点）按 UTF-8 接管，而不是在读 HTML 时兜底。
    """
    if _is_utf8(stream):
        return stream
    try:
        if mode == "r":
            return open(fd, "r", encoding="utf-8", closefd=False)
        return open(fd, "w", encoding="utf-8", buffering=1, closefd=False)
    except Exception:
        return stream if stream is not None else fallback


def _open_streams():
    inp = _ensure_utf8(sys.stdin, 0, "r", io.StringIO(""))
    out = _ensure_utf8(sys.stdout, 1, "w", io.StringIO(""))
    err = _ensure_utf8(sys.stderr, 2, "w", out)
    return inp, out, err


_STDIN, _STDOUT, _STDERR = _open_streams()

_user32 = ctypes.WinDLL("user32", use_last_error=True)
HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)
SWP_SHOWWINDOW = 0x0040
SWP_NOACTIVATE = 0x0010
FLASHW_ALL = 0x0003
FLASHW_TIMERNOFG = 0x0000000C
GA_ROOT = 2
SW_HIDE = 0
SW_SHOW = 5

INJECT = """
(function(){
  if (window.__guardBridge) return 'already';
  window.__guardBridge = 1;
  ['ready','show','hide','extend','close','timeup','theme','answers',
   'devExit','dismiss','quizCancel'].forEach(function(t){
    window.addEventListener('guard:'+t, function(e){
      try { window.pywebview.api.on_event(t, JSON.stringify(e.detail || {})); } catch (err) {}
    });
  });
  var st = document.createElement('style');
  st.textContent = '.guard-paused *{animation-play-state:paused !important}';
  document.head.appendChild(st);
  document.documentElement.classList.add('guard-paused');
  return 'ok';
})();
"""

CLICK_JS = """
(function(){
  var k = %s;
  if (k.indexOf('extend:') === 0) {
    var m = k.split(':')[1];
    var b = document.querySelector('.pill[data-minutes="' + m + '"]');
    if (b) { b.click(); return 'clicked'; }
    return 'notfound';
  }
  if (k === 'quit' || k === 'close') {
    var c = document.getElementById('closeBtn');
    if (c) { c.click(); return 'clicked'; }
    return 'notfound';
  }
  if (k === 'quiz:yes' || k === 'quiz:no') {
    var y = document.querySelector('.quiz-opt.is-yes');
    var n = document.querySelector('.quiz-opt.is-no');
    var t = (k === 'quiz:yes') ? y : n;
    if (t) { t.click(); return 'clicked'; }
    return 'notfound';
  }
  if (k === 'quiz:next' || k === 'quiz:extend' || k === 'quiz:really') {
    var map = {'quiz:next': '#quizNext', 'quiz:extend': '#quizExtend', 'quiz:really': '#quizReallyClose'};
    var el = document.querySelector(map[k]);
    if (el) { el.click(); return 'clicked'; }
    return 'notfound';
  }
  return 'notfound';
})();
"""

STATE_JS = "JSON.stringify(window.GuardScreen ? window.GuardScreen.getState() : {});"

# 渲染自检探针：字体是否真的加载、已知中文串的字形墨量/是否 tofu、
# DPI 与视口尺寸是否和请求的 bounds 一致。全屏与窗口两种尺寸各跑一遍。
PROBE_JS = """JSON.stringify((function(){
  var out = {ok: true};
  try {
    out.status = document.fonts.status;
    var fams = [];
    try { document.fonts.forEach(function(f){ fams.push([f.family, f.status]); }); } catch (e) {}
    out.fonts = fams;
    out.checks = {
      noto: document.fonts.check('32px "Noto Guard"'),
      smiley: document.fonts.check('32px "Smiley Guard"'),
      yahei: document.fonts.check('32px "Microsoft YaHei UI"')
    };
    out.dpr = window.devicePixelRatio || 1;
    out.iw = window.innerWidth; out.ih = window.innerHeight;
    out.screenW = screen.width; out.screenH = screen.height;
    var el = document.getElementById('title');
    var font = '';
    var size = 64;
    if (el) {
      var cs = getComputedStyle(el);
      out.title = {text: el.textContent, family: cs.fontFamily, size: cs.fontSize,
                   w: el.getBoundingClientRect().width, h: el.getBoundingClientRect().height};
      font = cs.font || '';
      var n = parseFloat(cs.fontSize); if (n > 8) size = n;
    }
    if (!font) font = size + 'px "Noto Guard", "Microsoft YaHei UI", sans-serif';
    var probe = '先停中文字';
    var c = document.createElement('canvas');
    var ctx = c.getContext('2d');
    ctx.font = font;
    var wpx = Math.max(1, Math.ceil(ctx.measureText(probe).width || size * probe.length));
    var hpx = Math.max(1, Math.ceil(size * 1.8));
    c.width = wpx; c.height = hpx;
    ctx = c.getContext('2d');
    ctx.font = font; ctx.fillStyle = '#ffffff'; ctx.textBaseline = 'top';
    ctx.fillText(probe, 0, 0);
    var data = ctx.getImageData(0, 0, c.width, c.height).data;
    var per = c.width / probe.length;
    var tiles = [];
    for (var i = 0; i < probe.length; i++) {
      var x0 = Math.floor(i * per), x1 = Math.ceil((i + 1) * per);
      var sum = 0, cnt = 0;
      for (var y = 0; y < c.height; y += 2) {
        for (var x = x0; x < x1; x++) {
          var a = data[(y * c.width + x) * 4 + 3];
          if (a > 0) { sum += a; cnt++; }
        }
      }
      tiles.push({sum: sum, cnt: cnt});
    }
    var blank = true;
    for (var k = 0; k < tiles.length; k++) { if (tiles[k].cnt > 0) { blank = false; } }
    var identical = true;
    var first = JSON.stringify(tiles[0]);
    for (var j = 1; j < tiles.length; j++) {
      if (JSON.stringify(tiles[j]) !== first) { identical = false; }
    }
    out.probe = {chars: probe, font: font, ink: tiles.map(function(t){return t.sum;}),
                 blank: blank, identical: identical, w: c.width, h: c.height};
  } catch (e) { out.ok = false; out.err = String(e); }
  return out;
})());"""

# 用于验收“多屏/DPI”：physical 窗口矩形 vs CSS 视口，二者比值即真实缩放。
METRICS_JS = """JSON.stringify({
  dpr: window.devicePixelRatio || 1,
  innerWidth: window.innerWidth, innerHeight: window.innerHeight,
  outerWidth: window.outerWidth, outerHeight: window.outerHeight,
  screenWidth: screen.width, screenHeight: screen.height,
  availWidth: screen.availWidth, availHeight: screen.availHeight
});"""


def emit(**payload) -> None:
    _STDOUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _STDOUT.flush()


def log(msg: str) -> None:
    """诊断日志走 stderr，由父进程转发（stdio 不能写坏 JSON 行协议）。"""
    _STDERR.write(f"[host {time.monotonic():.2f}] {msg}\n")
    _STDERR.flush()


def find_hwnd(title: str) -> int:
    import win32gui

    hwnd = win32gui.FindWindow(None, title)
    if hwnd:
        return int(win32gui.GetAncestor(hwnd, GA_ROOT))
    return 0


def rect_of(hwnd: int) -> list[int]:
    r = wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return [int(r.left), int(r.top), int(r.right), int(r.bottom)]


def is_topmost(hwnd: int) -> bool:
    import win32con
    import win32gui

    try:
        return bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)
    except Exception:
        return False


class Bridge:
    def __init__(self) -> None:
        self.ready = threading.Event()
        # 必须是私有名：pywebview 会递归遍历 js_api 的所有非下划线属性，
        # 把宿主对象（连同 pywebview Window / WinForms form）也暴露成 API 的一环，
        # 结果遍历到 native 控件树里疯狂报错、API 桥失效（自检探针因此拿不到事件）。
        self._host = None

    def on_event(self, kind: str, payload: str) -> str:
        try:
            data = json.loads(payload) if payload else {}
        except Exception:
            data = {}
        if kind == "extend":
            minutes = int(float(data.get("minutes", 0) or 0))
            emit(event="action", key=f"extend:{minutes}")
        elif kind == "answers":
            # 三问的完整答案（含时间戳），主程序落盘后仍要等“真的关掉”的 close
            emit(event="answers", answers=data)
        elif kind == "close":
            emit(event="action", key="quit")
        elif kind == "timeup":
            emit(event="timeup")
        elif kind in ("devExit", "dismiss", "quizCancel"):
            # 这三个是主程序 _drain_overlay_actions 直接认的事件名；旧桥没接，
            # 真点“开发者退出/叉”时页面只本地隐藏、主程序毫不知情（用户看到的就是卡住）。
            # 开发者退出要“点下去立刻有反馈”：宿主自己先把窗口撤了，不等 Tk 主线程。
            if kind == "devExit":
                host = getattr(self, "_host", None)
                if host is not None:
                    try:
                        host.hide_now()
                    except Exception:
                        pass
            payload = dict(data) if isinstance(data, dict) else {}
            payload.pop("type", None)
            emit(event=kind, **payload)
        else:
            emit(event="page", kind=kind, detail=data)
        return "ok"


class Host:
    def __init__(self, html: Path, bounds: tuple[int, int, int, int], probe: bool = False,
                 on_top: bool | None = None) -> None:
        self.html = html
        self.bounds = bounds
        self.probe = probe
        self.window = None
        self.hwnd = 0
        self.bridge = Bridge()
        self.bridge._host = self
        self._ready = threading.Event()
        self._cmds: "queue.Queue" = queue.Queue()
        self._closing = False
        self._allow_close = False
        self._visible = False
        self.title = "TabbitGuardOverlay"
        # 测试阶段默认不置顶、不抢焦点。置顶能力只保留给配置 overlay_topmost
        # 经 `--topmost 1` 显式开启；不再认环境变量，避免测试机上被残留变量偷偷置顶。
        self.on_top = bool(on_top)
        # 方案 A：独占全屏时只临时置顶，到点由 _pin 自动降级（不抢焦点）。
        self._topmost_until = 0.0

    # ------------------------------------------------------------------ 生命周期
    def hide_now(self) -> None:
        """把覆盖层立刻从屏幕上撤掉（SW_HIDE）。

        “开发者退出”点下去就该有反馈：这一步在宿主进程里直接做，不等主程序
        Tk 主线程（它可能正被 500ms tick 或别的事占着）。真正的进程收尾仍由
        主程序 finish_quit 负责。
        """
        try:
            if self.hwnd:
                _user32.ShowWindow(wt.HWND(int(self.hwnd)), SW_HIDE)
                self._visible = False
        except Exception:
            pass

    def start(self) -> None:
        vx, vy, vw, vh = self.bounds
        url = self.html.as_uri()
        log(f"start: html={self.html} bounds={self.bounds}")
        self.window = webview.create_window(
            self.title, url, x=vx, y=vy, width=vw, height=vh,
            frameless=True, easy_drag=False, on_top=self.on_top, resizable=False,
            focus=self.on_top, background_color="#000000", text_select=False,
            hidden=True, js_api=self.bridge,
        )
        # 拦截 Alt+F4 / window.close 等“关窗=逃跑”的旁路：只能由主程序用 close 命令销毁
        try:
            self.window.events.closing += self._on_native_close
        except Exception:
            pass
        threading.Thread(target=self._stdin_loop, daemon=True).start()
        threading.Thread(target=self._cmd_worker, daemon=True).start()
        # 清历史 tmp profile：这是旧版本留下的、可能几个 GB 的垃圾，限时限量、后台做。
        threading.Thread(target=_sweep_legacy_profiles, daemon=True).start()
        # private_mode=False + 固定 storage_path：
        #   1) 不再在 %TEMP% 里每次新建 tmpXXXX\EBWebView；
        #   2) pywebview 在关窗时对 private_mode 的仓库做 shutil.rmtree（UI 线程里删几百 MB，
        #      正是“退出卡一下”的一段），关掉 private_mode 就不再走这条销毁路径。
        # 本界面是本地 file:// 页面、不联网，profile 复用没有隐私顾虑。
        try:
            profile_path().mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        webview.start(self._after_start, gui="edgechromium", debug=False,
                      private_mode=False, storage_path=str(profile_path()),
                      http_server=False)

    def _after_start(self) -> None:
        log("after_start: gui loop up")
        deadline = time.monotonic() + 20
        page = None
        while time.monotonic() < deadline:
            try:
                page = self.window.evaluate_js("typeof window.GuardScreen")
                if page == "object":
                    break
            except Exception:
                page = None
            time.sleep(0.1)
        if page != "object":
            # 页面脚本没跑起来（file:// 加载失败/被拦/解析报错）——记下当时看到的值
            log(f"page not ready: typeof GuardScreen={page!r}")
        self.window.evaluate_js(INJECT)
        self.hwnd = find_hwnd(self.title)
        self._pin()
        self._ready.set()
        log(f"ready: hwnd={self.hwnd} webview2={_runtime_version()}")
        emit(event="ready", webview2=_runtime_version(), hwnd=self.hwnd)
        if self.probe:
            threading.Thread(target=self._probe_worker, daemon=True).start()
            return
        threading.Thread(target=self._enforce_loop, daemon=True).start()

    def _probe_worker(self) -> None:
        """自检：真的把首屏显示出来，用首屏同一个字体栈画一段中文，再取字形证据。"""
        try:
            # 页面脚本可能比 ready 事件晚到（file:// 冷启动、首次建 profile），
            # 再等最多 15 秒，别把"还没加载完"误判成渲染失败。
            for _ in range(150):
                try:
                    if self.window.evaluate_js("typeof window.GuardScreen") == "object":
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            spec = {
                "theme": "cream", "title": "先停一下下吧～", "minutes": 5, "session": 1,
                "stats": {"count": 1, "minutes": 0}, "extendOptions": [1, 2, 3, 4, 5],
                "remainingSeconds": None, "background": "", "blur": 6.0,
                "mode": "interrupt", "devExit": True, "state": "NORMAL",
            }
            self.window.evaluate_js(
                "document.documentElement.classList.remove('guard-paused');"
                "GuardScreen.update(%s); GuardScreen.show();" % json.dumps(spec))
            self._visible = True
            prev_fg = int(_user32.GetForegroundWindow())
            self.window.show()
            self._pin()
            self._restore_focus(prev_fg)
            # 等字体加载与首帧绘制（全屏尺寸下合成器更慢，给 2.5 秒）
            time.sleep(2.5)
            raw = self.window.evaluate_js(PROBE_JS)
            result = json.loads(raw) if raw else {"ok": False, "err": "empty"}
            result["bounds"] = list(self.bounds)
            result["hwnd"] = self.hwnd
            result["rect"] = rect_of(self.hwnd) if self.hwnd else [0, 0, 0, 0]
            result["topmost"] = is_topmost(self.hwnd) if self.hwnd else False
            result["webview2"] = _runtime_version()
            emit(event="probe", result=result)
        except Exception as exc:
            emit(event="probe", result={"ok": False, "err": f"{type(exc).__name__}: {exc}",
                                        "bounds": list(self.bounds)})
        time.sleep(0.3)
        self._shutdown()

    def _on_native_close(self) -> bool:
        """返回 False 取消关闭。Alt+F4 只会在日志里留证，不会绕过三问。"""
        if self._allow_close:
            return True
        log("blocked native close (Alt+F4 / window.close)")
        emit(event="native_close_blocked")
        return False

    def _want_top(self) -> bool:
        """永久置顶开关，或方案 A 的临时置顶未到期。"""
        return self.on_top or time.monotonic() < self._topmost_until

    def _pin(self) -> None:
        if not self.hwnd:
            self.hwnd = find_hwnd(self.title)
        if not self.hwnd:
            return
        vx, vy, vw, vh = self.bounds
        # 置顶只在配置显式开启 / 独占全屏临时窗口内生效；其余时间降回普通层叠窗口，
        # Alt+Tab / 任务栏都能越过它。
        target = HWND_TOPMOST if self._want_top() else HWND_NOTOPMOST
        _user32.SetWindowPos(wt.HWND(self.hwnd), target, vx, vy, vw, vh,
                             SWP_SHOWWINDOW | SWP_NOACTIVATE)

    def _restore_focus(self, prev_fg: int) -> None:
        """测试阶段默认不置顶：弹层只显示、不抢焦点，把前台还给原来的窗口。"""
        try:
            from guard import winutil
        except Exception:
            return
        if self.on_top:
            winutil.force_foreground(self.hwnd)
        elif prev_fg and prev_fg != self.hwnd:
            winutil.force_foreground(prev_fg)

    def _flash(self) -> None:
        """任务栏/标题栏闪烁提醒，不抢焦点。"""
        if not self.hwnd:
            return
        try:
            info = wt.FLASHWINFO()
            info.cbSize = ctypes.sizeof(info)
            info.hwnd = self.hwnd
            info.dwFlags = FLASHW_ALL | FLASHW_TIMERNOFG
            info.uCount = 3
            info.dwTimeout = 0
            _user32.FlashWindowEx(ctypes.byref(info))
        except Exception:
            pass

    def _enforce_loop(self) -> None:
        last_fg: bool | None = None
        while not self._closing:
            if self._visible:
                try:
                    self._pin()
                    if self.on_top:
                        if _user32.GetForegroundWindow() != self.hwnd:
                            from guard import winutil

                            winutil.force_foreground(self.hwnd)
                    # 非置顶路径：每秒只做“降级 + 读状态”，绝不抢前台
                    fg = _user32.GetForegroundWindow() == self.hwnd
                    if last_fg is None or fg != last_fg:
                        last_fg = fg
                        emit(event="info", hwnd=self.hwnd, rect=rect_of(self.hwnd),
                             topmost=is_topmost(self.hwnd), foreground=fg,
                             bounds=list(self.bounds))
                except Exception:
                    pass
            time.sleep(1.0)

    # ------------------------------------------------------------------ 命令
    def _stdin_loop(self) -> None:
        """只负责读命令入队：真正的 show/hide 交给工作线程，避免阻塞后续命令。"""
        for line in _STDIN:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except Exception:
                emit(event="error", message=f"非法命令：{line[:80]}")
                continue
            self._cmds.put((cmd.get("cmd"), cmd))
        self._cmds.put((None, None))

    def _cmd_worker(self) -> None:
        while True:
            name, cmd = self._cmds.get()
            if name is None:
                # stdin 已关闭（父进程退出，或用重定向/管道直接跑诊断）。
                # 不能在建窗中途就 destroy：WebView2 会以 E_ABORT 中止
                # CreateCoreWebView2ControllerAsync，看起来像"初始化失败"。
                # 探针模式由 _probe_worker 自己收尾；普通模式等就绪后再关。
                if not self.probe:
                    self._ready.wait(timeout=25)
                    self._shutdown()
                return
            if name in ("show", "update", "hide") and not self._ready.wait(timeout=20):
                emit(event="error", message="页面尚未就绪")
                continue
            try:
                self._dispatch(name, cmd)
            except Exception as exc:
                emit(event="error", message=f"{type(exc).__name__}: {exc}")
        self._shutdown()

    def _dispatch(self, name: str, cmd: dict) -> None:
        log(f"cmd={name} hwnd={self.hwnd} visible={self._visible}")
        if name == "show":
            spec = cmd.get("spec") or {}
            title = str(spec.get("title") or "")
            # 运行期证据（子进程侧）：证明注入前拿到的是正确码点，而不是被 stdin 解坏
            log(f"overlay_title={title!r} path=web utf8_bytes={len(title.encode('utf-8'))}")
            # 只下发纯 ASCII 的 JSON（中文用 \\uXXXX 转义）：冻结后 pythonnet 把非 ASCII
            # 字符串转 .NET String 时会在 UTF-16 编码上踩到代理项，整段脚本直接失败。
            self.window.evaluate_js(
                "document.documentElement.classList.remove('guard-paused');"
                "GuardScreen.update(%s); GuardScreen.show();" % json.dumps(spec))
            # 脚本若被宿主吞掉（pywebview 只记日志不抛），这里能立刻发现：宁可回退静态界面，
            # 也不要给用户一块看不出问题的黑屏。
            expected = str(spec.get("title") or "")
            actual = self.window.evaluate_js("window.GuardScreen.getState().title")
            if expected and actual != expected:
                raise RuntimeError(f"页面未应用首屏状态（title={actual!r}）")
            log("show: js done")
            self._visible = True
            # pywebview 的 show() 会顺带激活窗口；先记住原来的前台，显示完再还回去。
            prev_fg = int(_user32.GetForegroundWindow())
            # 必须走 pywebview 的 show()：直接 ShowWindow 会让 WebView2 认为窗口仍不可见，
            # 合成器不刷新，屏幕上就是一片黑。
            self.window.show()
            log("show: window.show done")
            time.sleep(0.15)
            self._pin()
            self._restore_focus(prev_fg)
            log("show: pinned(non-topmost)" + (" foreground" if self.on_top else ""))
            self._flash()
            emit(event="shown", hwnd=self.hwnd, rect=rect_of(self.hwnd),
                 topmost=is_topmost(self.hwnd),
                 foreground=_user32.GetForegroundWindow() == self.hwnd, bounds=list(self.bounds))
        elif name == "update":
            spec = cmd.get("spec") or {}
            title = str(spec.get("title") or "")
            if title:
                log(f"overlay_title={title!r} path=web utf8_bytes={len(title.encode('utf-8'))}")
            self.window.evaluate_js("GuardScreen.update(%s);" % json.dumps(spec))
            if spec.get("visible", True):
                emit(event="shown", hwnd=self.hwnd, rect=rect_of(self.hwnd),
                     topmost=is_topmost(self.hwnd),
                     foreground=_user32.GetForegroundWindow() == self.hwnd, bounds=list(self.bounds))
        elif name == "topmost":
            # 方案 A：临时置顶 N 秒；到期后 _pin/_enforce_loop 自动降回 NOTOPMOST。
            try:
                sec = float(cmd.get("seconds", 0) or 0)
            except Exception:
                sec = 0.0
            if sec <= 0:
                emit(event="error", message="topmost 秒数非法")
                return
            self._topmost_until = time.monotonic() + sec
            self._pin()
            log(f"topmost: temp {sec:.1f}s hwnd={self.hwnd}")
            emit(event="topmost", seconds=sec, topmost=is_topmost(self.hwnd), hwnd=self.hwnd)
        elif name == "hide":
            self._visible = False
            log("hide: js start")
            self.window.evaluate_js(
                "GuardScreen.hide(); document.documentElement.classList.add('guard-paused');")
            log("hide: js done")
            self.window.hide()
            log("hide: window.hide done")
            emit(event="hidden", hwnd=self.hwnd)
        elif name == "click":
            key = str(cmd.get("key", ""))
            result = self.window.evaluate_js(CLICK_JS % json.dumps(key))
            if result != "clicked":
                emit(event="error", message=f"按钮不存在/不可用：{key}")
        elif name == "state":
            raw = self.window.evaluate_js(STATE_JS)
            emit(event="state", state=json.loads(raw) if raw else {})
        elif name == "metrics":
            emit(event="metrics", metrics=self._metrics())
        elif name == "eval":
            # 诊断/自检用：执行一段脚本并把返回值回传（script 必须是纯 ASCII 的表达式）
            raw = self.window.evaluate_js(str(cmd.get("script", "")))
            try:
                data = json.loads(raw) if isinstance(raw, str) and raw else raw
            except Exception:
                data = raw
            emit(event="eval", tag=cmd.get("want"), data=data)
        elif name == "rect":
            # 验收用：返回页面元素在 CSS 坐标系里的矩形（配合鼠标真点击做“按钮可点”断言）
            sel = str(cmd.get("selector", ""))
            raw = self.window.evaluate_js(
                "(function(){var e=document.querySelector(%s);"
                "if(!e) return '';var r=e.getBoundingClientRect();"
                "return JSON.stringify({x:r.x,y:r.y,w:r.width,h:r.height});})()"
                % json.dumps(sel))
            try:
                emit(event="rect", selector=sel, rect=json.loads(raw) if raw else None)
            except Exception:
                emit(event="rect", selector=sel, rect=None)
        elif name == "info":
            emit(event="info", hwnd=self.hwnd, rect=rect_of(self.hwnd) if self.hwnd else [0, 0, 0, 0],
                 topmost=is_topmost(self.hwnd) if self.hwnd else False,
                 foreground=bool(self.hwnd) and _user32.GetForegroundWindow() == self.hwnd,
                 bounds=list(self.bounds))
        elif name == "close":
            self._shutdown()
        else:
            emit(event="error", message=f"未知命令：{name}")

    def _shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._allow_close = True
        emit(event="closed")
        try:
            self.window.destroy()
        except Exception:
            pass

    def _metrics(self) -> dict:
        """把真实窗口物理矩形和页面 CSS 视口一起报出来，验收据此断言 DPI 缩放。"""
        raw = {}
        try:
            text = self.window.evaluate_js(METRICS_JS)
            raw = json.loads(text) if text else {}
        except Exception:
            raw = {}
        rect = rect_of(self.hwnd) if self.hwnd else [0, 0, 0, 0]
        vx, vy, vw, vh = self.bounds
        rect_w = rect[2] - rect[0]
        rect_h = rect[3] - rect[1]
        inner_w = float(raw.get("innerWidth") or 0)
        return {
            "dpr": float(raw.get("dpr") or 1.0),
            "innerWidth": raw.get("innerWidth"),
            "innerHeight": raw.get("innerHeight"),
            "screen": {"width": raw.get("screenWidth"), "height": raw.get("screenHeight"),
                       "availWidth": raw.get("availWidth"), "availHeight": raw.get("availHeight")},
            "rect": rect,
            "bounds": [vx, vy, vw, vh],
            "covers_bounds": (rect_w == vw and rect_h == vh),
            # 物理像素 / CSS 像素，应约等于 force-device-scale-factor
            "effective_scale": round(rect_w / inner_w, 4) if inner_w else None,
        }


def _runtime_version() -> str:
    try:
        import winreg

        for root, path in (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
        ):
            try:
                with winreg.OpenKey(root, path) as k:
                    return str(winreg.QueryValueEx(k, "pv")[0])
            except OSError:
                continue
    except Exception:
        pass
    return "unknown"


def main(argv=None) -> int:
    from guard.paths import ASSETS_DIR

    ap = argparse.ArgumentParser()
    ap.add_argument("--html", default=str(ASSETS_DIR / "guard-screen.html"))
    ap.add_argument("--bounds", default="0,0,1920,1080")
    # 自检探针：建窗后按真实字体渲染一段已知中文，回报字体/字形/DPI，然后自己退出。
    ap.add_argument("--probe", action="store_true")
    # 置顶开关：默认关（0）；只有配置 overlay_topmost=true 时才由父进程传 1。
    ap.add_argument("--topmost", type=int, default=None)
    args = ap.parse_args(argv)
    vx, vy, vw, vh = (int(x) for x in args.bounds.split(","))
    try:
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass
    on_top = None if args.topmost is None else bool(int(args.topmost))
    Host(Path(args.html), (vx, vy, vw, vh), probe=bool(args.probe), on_top=on_top).start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
