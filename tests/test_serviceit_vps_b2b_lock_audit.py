"""Offline tests for the metadata-only B2B release lock observation."""
import importlib.util
import os
from pathlib import Path
import sys

import pytest

PATH = Path(__file__).resolve().parents[1] / "ops/serviceit_vps_b2b_lock_audit.py"
SPEC = importlib.util.spec_from_file_location("lock_audit", PATH)
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux VPS lock metadata")


def lock(config, mode=0o600):
    path = config / audit.LOCK_NAME
    path.write_bytes(b"fixture")
    path.chmod(mode)
    return path


def test_private_lock_is_observed_without_modifying_it(tmp_path):
    path = lock(tmp_path)
    before = path.stat()
    assert audit.trusted_lock(tmp_path)
    after = path.stat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns, after.st_size) == (
        before.st_ino, before.st_mode, before.st_mtime_ns, before.st_size
    )
    assert path.read_bytes() == b"fixture"


def test_missing_lock_is_not_created(tmp_path):
    assert not audit.trusted_lock(tmp_path)
    assert not (tmp_path / audit.LOCK_NAME).exists()


@pytest.mark.parametrize("mode", [0o644, 0o400, 0o660])
def test_untrusted_permissions(tmp_path, mode):
    lock(tmp_path, mode)
    assert not audit.trusted_lock(tmp_path)


def test_symlink_lock_is_rejected(tmp_path):
    target = tmp_path / "target"
    target.touch(mode=0o600)
    (tmp_path / audit.LOCK_NAME).symlink_to(target)
    assert not audit.trusted_lock(tmp_path)


def test_hardlinked_lock_is_rejected(tmp_path):
    path = lock(tmp_path)
    os.link(path, tmp_path / "second")
    assert not audit.trusted_lock(tmp_path)


def test_fifo_is_rejected_without_blocking(tmp_path):
    os.mkfifo(tmp_path / audit.LOCK_NAME, 0o600)
    assert not audit.trusted_lock(tmp_path)


def test_symlink_config_is_rejected(tmp_path):
    config = tmp_path / "real"
    config.mkdir()
    lock(config)
    alias = tmp_path / "alias"
    alias.symlink_to(config, target_is_directory=True)
    assert not audit.trusted_lock(alias)


def test_busy_lock_is_not_acquired_or_released(tmp_path):
    import fcntl

    path = lock(tmp_path)
    with path.open("rb+") as held, path.open("rb+") as observer:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert audit.trusted_lock(tmp_path)
        with pytest.raises(BlockingIOError):
            fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_wrong_owner_is_rejected(tmp_path, monkeypatch):
    lock(tmp_path)
    monkeypatch.setattr(audit.os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    assert not audit.trusted_lock(tmp_path)
