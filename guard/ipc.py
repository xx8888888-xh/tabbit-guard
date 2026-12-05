"""单实例 + 本机控制通道（127.0.0.1），供 --probe / --panel / 验收脚本查询或操作。"""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

PORT_START = 47823
PORT_RANGE = 6


def instance_file(data_dir: Path) -> Path:
    return Path(data_dir) / "instance.json"


def write_instance(data_dir: Path, port: int, name: str = "instance.json") -> None:
    import os

    try:
        path = Path(data_dir) / name
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def read_port(data_dir: Path, name: str = "instance.json") -> int | None:
    return read_port_file(Path(data_dir) / name)


def read_port_file(path: Path) -> int | None:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return int(raw["port"])
    except Exception:
        return None


def send_command(data_dir: Path, cmd: dict, timeout: float = 1.5) -> dict | None:
    return send_command_file(instance_file(Path(data_dir)), cmd, timeout)


def _recv_line(sock: socket.socket, limit: int = 4 * 1024 * 1024) -> str:
    """读到换行或对端关闭为止：单次 recv 会把大一点的状态/错误响应截断。"""
    chunks: list[bytes] = []
    size = 0
    while size < limit:
        chunk = sock.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks).decode("utf-8", "replace").strip()


def send_command_file(path: Path, cmd: dict, timeout: float = 1.5) -> dict | None:
    port = read_port_file(path)
    if not port:
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall((json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8"))
            data = _recv_line(s)
            return json.loads(data) if data else None
    except Exception:
        return None


class ControlServer(threading.Thread):
    def __init__(self, handler, data_dir: Path, *, port_start: int = PORT_START,
                 port_range: int = PORT_RANGE, instance_name: str = "instance.json") -> None:
        super().__init__(daemon=True)
        self.handler = handler
        self.data_dir = Path(data_dir)
        self.port_start = int(port_start)
        self.port_range = int(port_range)
        self.instance_name = instance_name
        self.port: int | None = None
        self._sock: socket.socket | None = None
        self._stop = threading.Event()

    def start_server(self) -> int | None:
        for port in range(self.port_start, self.port_start + self.port_range):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                # Windows 上 SO_REUSEADDR 允许同端口重复 bind，会悄悄起两个守卫；
                # 优先用独占绑定，让第二个实例明确失败（再由命名互斥体兜底）。
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except (AttributeError, OSError):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", port))
                s.listen(8)
                s.settimeout(0.5)
                self._sock = s
                self.port = port
                write_instance(self.data_dir, port, self.instance_name)
                self.start()
                return port
            except OSError:
                try:
                    s.close()
                except Exception:
                    pass
                continue
        return None

    def run(self) -> None:  # pragma: no cover - IO 线程
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    # 空闲连接不能无限期占住唯一服务线程：超时后放弃这次请求。
                    conn.settimeout(5.0)
                    line = _recv_line(conn, limit=8192)
                    cmd = json.loads(line) if line else {}
                    reply = self.handler(cmd)
                    conn.sendall((json.dumps(reply or {}, ensure_ascii=False) + "\n").encode("utf-8"))
                except Exception as exc:
                    try:
                        conn.sendall((json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n").encode("utf-8"))
                    except Exception:
                        pass

    def stop(self) -> None:  # pragma: no cover
        self._stop.set()
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass
        try:
            (self.data_dir / self.instance_name).unlink()
        except Exception:
            pass
