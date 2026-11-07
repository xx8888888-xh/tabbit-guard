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
    try:
        (Path(data_dir) / name).write_text(
            json.dumps({"port": port, "pid": __import__("os").getpid()}), encoding="utf-8")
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


def send_command_file(path: Path, cmd: dict, timeout: float = 1.5) -> dict | None:
    port = read_port_file(path)
    if not port:
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.sendall((json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8"))
            data = s.recv(65536).decode("utf-8", "replace").strip()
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
                    line = conn.recv(8192).decode("utf-8", "replace").strip()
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
