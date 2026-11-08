"""密码存储：只存摘要、DPAPI 包裹、ACL 仅当前用户、文件里没有明文。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from guard import config, gate_store

# 测试固定值：假密码，绝不是真实密码。三段拼接，避免仓库里出现连续明文字节。
FAKE = "test-only" "-not" "-real"


@pytest.fixture()
def gate(tmp_path: Path, monkeypatch):
    path = tmp_path / "gate.dat"
    monkeypatch.setenv("TABBIT_GUARD_GATE", str(path))
    return path


def test_roundtrip_and_no_plaintext(gate: Path):
    info = gate_store.save_password(FAKE, gate)
    assert gate.exists() and info["bytes"] > 0
    assert gate_store.is_configured(gate)
    assert gate_store.verify(FAKE, gate) == (True, "ok")
    assert gate_store.verify(FAKE + "x", gate)[0] is False

    raw = gate.read_bytes()
    for enc in ("utf-8", "ascii", "utf-16-le"):
        assert FAKE.encode(enc) not in raw
    for marker in (b"salt_hex", b"hash_hex", b"pbkdf2", b'"v":'):
        assert marker not in raw
    # 密文里不该有可读的长 ASCII 串。DPAPI 随机密文偶尔会出现 8 字节可打印序列，
    # 属于概率事件；按 12 字节判定（概率可忽略），避免这条安全测试自己抖动。
    runs = sum(1 for i in range(len(raw) - 11) if all(32 <= b < 127 for b in raw[i:i + 12]))
    assert runs == 0


def test_record_shape(gate: Path):
    gate_store.save_password(FAKE, gate)
    record, reason = gate_store.load_record(gate)
    assert reason == "ok"
    assert record["v"] == 1 and record["alg"] == "pbkdf2_hmac_sha256"
    assert int(record["iter"]) >= 200000
    assert len(bytes.fromhex(record["salt_hex"])) == 16
    assert len(bytes.fromhex(record["hash_hex"])) == 32


def test_dpapi_fails_on_tamper_or_other_entropy(gate: Path):
    gate_store.save_password(FAKE, gate)
    cipher = gate.read_bytes()
    assert gate_store.dpapi_unprotect(cipher) is not None
    assert gate_store.dpapi_unprotect(cipher, b"other-app") is None
    gate.write_bytes(b"\x00" * 32)
    record, reason = gate_store.load_record(gate)
    assert record is None
    assert reason == "dpapi_failed" or reason.startswith("read_failed")
    assert gate_store.verify(FAKE, gate)[0] is False


def test_missing_file_is_not_configured(gate: Path):
    record, reason = gate_store.load_record(gate)
    assert record is None and reason == "not_configured"


def test_acl_only_current_user(gate: Path):
    info = gate_store.save_password(FAKE, gate)
    assert info["ok"], info
    assert gate_store.acl_check(gate)[0]


def test_config_has_no_password_field():
    names = set(config.Config.__dataclass_fields__)
    assert "browser_exe" in names
    assert not any("pass" in n.lower() or "secret" in n.lower() for n in names)


def test_written_json_never_hits_disk_plain(gate: Path, tmp_path: Path):
    """落盘临时文件也只能是 DPAPI 密文；写完不留 .tmp。"""
    gate_store.save_password(FAKE, gate)
    leftovers = [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []
    blob = gate.read_bytes()
    with pytest.raises(Exception):
        json.loads(blob.decode("utf-8"))
