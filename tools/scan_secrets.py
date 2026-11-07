"""明文检索：确认密码没有以任何形式落盘。

密码**只从 stdin 读**（不接受命令行参数、不读环境变量、不写任何文件、不回显）。
扫描范围：仓库（排除 .venv/.git/build）、数据目录、gate.dat 所在目录、PNG 截图、诊断 zip
（含 zip 内成员，逐个读进内存）。按 UTF-8 / ASCII / UTF-16LE 三种编码匹配。

用法：
  $p = Read-Host "输入密码（仅本次内存使用）" | .\\.venv\\Scripts\\python.exe tools\\scan_secrets.py
预期：命中 0 时退出码 0；有命中打印文件路径和偏移（不打印密码本身），退出码 1。
"""
from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

SKIP_DIRS = {".venv", ".git", "__pycache__", ".pytest_cache", "build", "node_modules"}
CHUNK = 8 * 1024 * 1024


def needles(password: str) -> list[bytes]:
    raw = password.encode("utf-8")
    out = [raw, password.encode("ascii", "ignore"), password.encode("utf-16-le")]
    seen = []
    for n in out:
        if n and n not in seen:
            seen.append(n)
    return seen


def scan_bytes(data: bytes, patterns: list[bytes]) -> list[int]:
    hits: list[int] = []
    for pat in patterns:
        start = 0
        while True:
            idx = data.find(pat, start)
            if idx < 0:
                break
            hits.append(idx)
            start = idx + 1
    return hits


def scan_file(path: Path, patterns: list[bytes]) -> list[int]:
    hits: list[int] = []
    try:
        with path.open("rb") as f:
            base = 0
            tail = b""
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                buf = tail + chunk
                for off in scan_bytes(buf, patterns):
                    hits.append(base - len(tail) + off)
                keep = max((len(p) for p in patterns), default=0) - 1
                tail = buf[-keep:] if keep > 0 else b""
                base += len(chunk)
    except OSError:
        return []
    return hits


def walk(root: Path, exclude_paths: set[Path]) -> list[Path]:
    out: list[Path] = []
    for p in root.rglob("*"):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p in exclude_paths:
            continue
        if p.is_file() and not p.is_symlink():
            out.append(p)
    return out


def scan_zip(path: Path, patterns: list[bytes]) -> tuple[int, list[str]]:
    hits: list[str] = []
    members = 0
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                members += 1
                data = zf.read(info)
                for off in scan_bytes(data, patterns):
                    hits.append(f"{path}!{info.filename} 偏移 {off}")
                if info.filename.lower().endswith((".zip",)):
                    try:
                        import io

                        with zipfile.ZipFile(io.BytesIO(data)) as inner:
                            for i2 in inner.infolist():
                                if i2.is_dir():
                                    continue
                                members += 1
                                d2 = inner.read(i2)
                                for off in scan_bytes(d2, patterns):
                                    hits.append(f"{path}!{info.filename}!{i2.filename} 偏移 {off}")
                    except Exception:
                        pass
    except Exception as exc:
        print(f"[警告] 打不开 zip：{path}（{type(exc).__name__}）")
    return members, hits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="密码明文检索（密码从 stdin 读）")
    ap.add_argument("--root", default=".", help="仓库根目录（默认当前目录）")
    ap.add_argument("--data-dir", action="append", default=[], help="额外扫描的数据目录（可多次）")
    ap.add_argument("--gate-dir", action="append", default=[], help="gate.dat 所在目录（可多次）")
    ap.add_argument("--zip", action="append", default=[], help="额外扫描的 zip（可多次）")
    args = ap.parse_args(argv)

    password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        print("没有从 stdin 读到密码；用法：$p = Read-Host ... | python tools\\scan_secrets.py")
        return 2
    patterns = needles(password)

    root = Path(args.root).resolve()
    targets = walk(root, set())
    for d in list(args.data_dir) + list(args.gate_dir):
        p = Path(d)
        if p.exists():
            targets += walk(p, set())
    existing = {p.resolve() for p in targets}
    for z in args.zip:
        p = Path(z)
        if p.exists() and p.resolve() not in existing:
            targets.append(p)

    files = 0
    members = 0
    hits: list[str] = []
    for p in targets:
        if p.suffix.lower() == ".zip" or zipfile.is_zipfile(p):
            n, found = scan_zip(p, patterns)
            members += n
            hits += found
        else:
            files += 1
            for off in scan_file(p, patterns):
                hits.append(f"{p} 偏移 {off}")

    print(f"扫描 {files} 个文件（含 zip 内 {members} 个成员），命中 {len(hits)}")
    for h in hits[:40]:
        print(f"  命中：{h}")
    if len(hits) > 40:
        print(f"  ……另有 {len(hits) - 40} 处命中未列出")
    return 0 if not hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
