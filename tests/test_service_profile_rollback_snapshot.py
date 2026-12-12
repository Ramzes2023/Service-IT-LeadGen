"""Offline regression tests for the coordinator service-profile rollback material."""
import importlib.util
import json
import stat
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "ops" / "serviceit_vps_b2b_v37_quality_release.py"
spec = importlib.util.spec_from_file_location("service_profile_release", MODULE)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def test_service_profile_rollback_is_versioned_and_private(tmp_path):
    original = 'services:\n  coordinator:\n    image: "sha256:old"\n'
    manifest = {"version": 1, "run_id": "1234567", "old_image": "sha256:old"}
    release.persist_service_profile_rollback(tmp_path, original, manifest)
    pin = tmp_path / "rollback.compose.yml"
    metadata = tmp_path / "rollback.json"
    assert pin.read_text() == original
    assert json.loads(metadata.read_text()) == manifest
    assert stat.S_IMODE(pin.stat().st_mode) == 0o600
    assert stat.S_IMODE(metadata.stat().st_mode) == 0o600


def test_service_profile_rollback_does_not_overwrite_prior_run(tmp_path):
    release.persist_service_profile_rollback(tmp_path, "original", {"version": 1})
    with pytest.raises(FileExistsError):
        release.persist_service_profile_rollback(tmp_path, "different", {"version": 2})
    assert (tmp_path / "rollback.compose.yml").read_text() == "original"
    assert json.loads((tmp_path / "rollback.json").read_text()) == {"version": 1}


def test_service_profile_rollback_fails_closed_on_symlink(tmp_path):
    original = tmp_path / "untouched"
    original.write_text("untouched")
    (tmp_path / "rollback.compose.yml").symlink_to(original)
    with pytest.raises(FileExistsError):
        release.persist_service_profile_rollback(tmp_path, "changed", {"version": 1})
    assert original.read_text() == "untouched"
    assert not (tmp_path / "rollback.json").exists()
