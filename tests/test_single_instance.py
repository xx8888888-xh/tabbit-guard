"""单实例互斥体：同一数据目录只能有一个守门员进程。"""
from __future__ import annotations

import sys

import pytest

from run import _acquire_single_instance

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows 命名互斥体")


def test_same_data_dir_is_exclusive(tmp_path):
    assert _acquire_single_instance(tmp_path) is True
    assert _acquire_single_instance(tmp_path) is False


def test_different_data_dirs_are_independent(tmp_path):
    assert _acquire_single_instance(tmp_path / "a") is True
    assert _acquire_single_instance(tmp_path / "b") is True
