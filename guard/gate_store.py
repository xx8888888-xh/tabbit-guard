"""密码门禁的本地存储：PBKDF2 摘要 + Windows DPAPI（当前用户）+ ACL 收紧。

只存四件事：版本、算法、迭代次数、随机 salt、派生摘要。整段 JSON 在落盘前被
DPAPI 包成不透明二进制，文件里没有明文、没有可读 JSON、没有 Base64 明文。

- 位置：%LOCALAPPDATA%\\TabbitGuard\\gate.dat（测试用 TABBIT_GUARD_GATE 覆盖）
- 校验只在进程内做；读路径不写任何临时文件
- 换用户 / 换机器 → DPAPI 解不开 → 视为“未设置”，不会把人锁死
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path

ITERATIONS = 210000
SALT_BYTES = 16
DKLEN = 32
ALG = "pbkdf2_hmac_sha256"
VERSION = 1
ENTROPY = b"TabbitGuard/PasswordGate/v1"
MAX_FILE_BYTES = 8192


class GateError(Exception):
    """写盘 / 加密失败（只带原因，不带任何密码材料）。"""


# --------------------------------------------------------------------------- #
# DPAPI（crypt32）
# --------------------------------------------------------------------------- #
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(_BLOB), wt.LPCWSTR, ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.c_void_p,
    wt.DWORD, ctypes.POINTER(_BLOB),
]
_crypt32.CryptProtectData.restype = wt.BOOL
_crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(_BLOB), ctypes.c_void_p,
    ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB),
]
_crypt32.CryptUnprotectData.restype = wt.BOOL
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]

CRYPTPROTECT_UI_FORBIDDEN = 0x01
CREATE_NO_WINDOW = 0x08000000


def _to_blob(data: bytes) -> "tuple[_BLOB, ctypes.Array]":
    n = len(data)
    if n:
        buf = (ctypes.c_ubyte * n).from_buffer_copy(data)
    else:
        buf = (ctypes.c_ubyte * 1)()
    return _BLOB(n, ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def _read_blob(blob: _BLOB) -> bytes:
    try:
        return bytes(bytearray(blob.pbData[: blob.cbData]))
    finally:
        if blob.pbData:
            _kernel32.LocalFree(ctypes.cast(blob.pbData, ctypes.c_void_p))


def dpapi_protect(data: bytes, entropy: bytes = ENTROPY) -> bytes:
    src, _keep = _to_blob(data)
    ent, _keep2 = _to_blob(entropy)
    out = _BLOB()
    ok = _crypt32.CryptProtectData(ctypes.byref(src), None, ctypes.byref(ent), None, None,
                                   CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise GateError(f"dpapi_protect_failed:{ctypes.get_last_error()}")
    return _read_blob(out)


def dpapi_unprotect(data: bytes, entropy: bytes = ENTROPY) -> bytes | None:
    src, _keep = _to_blob(data)
    ent, _keep2 = _to_blob(entropy)
    out = _BLOB()
    ok = _crypt32.CryptUnprotectData(ctypes.byref(src), None, ctypes.byref(ent), None, None,
                                     CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        return None
    return _read_blob(out)


# --------------------------------------------------------------------------- #
# 摘要
# --------------------------------------------------------------------------- #
def derive(password: str, salt: bytes, iterations: int = ITERATIONS) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=DKLEN)


def _record(password: str) -> dict:
    salt = secrets.token_bytes(SALT_BYTES)
    return {
        "v": VERSION,
        "alg": ALG,
        "iter": ITERATIONS,
        "salt_hex": salt.hex(),
        "hash_hex": derive(password, salt).hex(),
    }


def _payload_of(record: dict) -> tuple[bytes, bytes] | None:
    try:
        if int(record.get("v")) != VERSION or record.get("alg") != ALG:
            return None
        iterations = int(record["iter"])
        if iterations < 200000:
            return None
        salt = bytes.fromhex(str(record["salt_hex"]))
        stored = bytes.fromhex(str(record["hash_hex"]))
        if len(salt) != SALT_BYTES or len(stored) != DKLEN:
            return None
        return salt, stored
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# ACL（仅当前用户）
# --------------------------------------------------------------------------- #
def _current_user_sid():
    import win32security

    user = os.environ.get("USERNAME") or ""
    sid, _domain, _type = win32security.LookupAccountName(None, user)
    return sid


def acl_check(path: Path) -> tuple[bool, str]:
    """DACL 里只允许当前用户一条完全控制 ACE；返回 (是否生效, 人话说明)。"""
    import ntsecuritycon
    import win32security

    try:
        sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
        dacl = sd.GetSecurityDescriptorDacl()
        if dacl is None:
            return False, "没有 DACL"
        me = _current_user_sid()
        count = dacl.GetAceCount()
        if count == 0:
            return False, "DACL 为空"
        for i in range(count):
            ace = dacl.GetAce(i)
            (ace_type, ace_flags), mask, sid = ace[0], ace[1], ace[2]
            if ace_type != ntsecuritycon.ACCESS_ALLOWED_ACE_TYPE:
                return False, f"存在非允许型 ACE（type={ace_type}）"
            if ace_flags & 0x10:  # INHERITED_ACE
                return False, "仍存在继承 ACE"
            if sid != me:
                try:
                    name = "、".join(str(x) for x in win32security.LookupAccountSid(None, sid)[:2])
                except Exception:
                    name = "未知主体"
                return False, f"存在其它用户/组的 ACE：{name}"
            if mask & ntsecuritycon.FILE_ALL_ACCESS != ntsecuritycon.FILE_ALL_ACCESS:
                return False, "当前用户没有完全控制权限"
        return True, f"仅当前用户 1 条完全控制 ACE（count={count}）"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def apply_acl(path: Path) -> dict:
    """icacls 收紧到仅当前用户；随后用 win32security 复核是否真的生效。"""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    applied = False
    raw = ""
    try:
        r = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=20,
        )
        applied = r.returncode == 0
        raw = ((r.stdout or "") + (r.stderr or "")).strip()[:300]
    except Exception as exc:
        raw = f"{type(exc).__name__}: {exc}"
    ok, detail = acl_check(path)
    return {"applied": applied, "ok": ok, "detail": detail, "raw": raw}


# --------------------------------------------------------------------------- #
# 读写
# --------------------------------------------------------------------------- #
def save_password(password: str, path: Path | None = None) -> dict:
    """首次设置：写 gate.dat（DPAPI 密文），再收紧并复核 ACL。返回诊断信息（不含密码）。"""
    from .paths import gate_path

    path = Path(path) if path else gate_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not password:
        raise GateError("empty_password")
    cipher = dpapi_protect(json.dumps(_record(password), separators=(",", ":")).encode("utf-8"))
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(cipher)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)
    except Exception as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise GateError(f"write_failed:{type(exc).__name__}") from exc
    info = apply_acl(path)
    return {"path": str(path), "bytes": len(cipher), **info}


def load_record(path: Path | None = None) -> tuple[dict | None, str]:
    """读回摘要记录；任何失败都视为“未设置”，不抛异常、不写盘。"""
    from .paths import gate_path

    path = Path(path) if path else gate_path()
    if not path.exists():
        return None, "not_configured"
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None, "oversize"
        cipher = path.read_bytes()
        plain = dpapi_unprotect(cipher)
        if plain is None:
            return None, "dpapi_failed"
        record = json.loads(plain.decode("utf-8"))
        if not isinstance(record, dict) or _payload_of(record) is None:
            return None, "bad_record"
        return record, "ok"
    except Exception as exc:
        return None, f"read_failed:{type(exc).__name__}"


def verify(password: str, path: Path | None = None) -> tuple[bool, str]:
    """进程内校验：只读 gate.dat + PBKDF2，不写任何文件。"""
    record, reason = load_record(path)
    if record is None:
        return False, reason
    payload = _payload_of(record)
    if payload is None:
        return False, "bad_record"
    salt, stored = payload
    got = derive(password, salt, int(record["iter"]))
    return hmac.compare_digest(got, stored), "ok"


def is_configured(path: Path | None = None) -> bool:
    return load_record(path)[0] is not None
