"""Offline release entrypoint tests; no production, network, Docker, or CRM."""
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("classifier_entrypoint", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def entry(tmp_path, monkeypatch):
    stage = tmp_path / "serviceit" / "staging" / "b2b-guarded-1234567"
    stage.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(cutover.Path, "home", lambda: tmp_path)
    for name in ("SERVICEIT_B2B_RELEASE_MODE", "SERVICEIT_B2B_RELEASE_PLAN_SHA256",
                 "SERVICEIT_B2B_RELEASE_HEAD_SHA"):
        monkeypatch.delenv(name, raising=False)

    def put(path, data):
        path.write_bytes(data)
        path.chmod(0o600)
        return hashlib.sha256(data).hexdigest()

    old_sha = "a" * 64
    new_sha = put(stage / cutover.CLASSIFIER, b"classifier")
    backup_sha = put(stage / "serviceit_vps_pg_backup.py", b"backup")
    expected = {name: (str(i) * 64, "sha256:" + str(i+2) * 64)
                for i, name in enumerate(cutover.CLASSIFIER_ROLES, 1)}
    plan = {
        "schema": 1, "run_id": "1234567", "head_sha": "f" * 40,
        "audit_epoch": int(cutover.time.time()),
        "old_sha": old_sha, "new_sha": new_sha, "backup_sha": backup_sha,
        "coordinator": {"container": "c" * 64, "image": "sha256:" + "d" * 64},
        "services": {name: {"container": pair[0], "image": pair[1]}
                     for name, pair in expected.items()},
    }

    def bind(data=None):
        data = json.dumps(plan).encode() if data is None else data
        digest = put(stage / "classifier-release.json", data)
        monkeypatch.setenv("SERVICEIT_B2B_RELEASE_PLAN_SHA256", digest)
        monkeypatch.setenv("SERVICEIT_B2B_RELEASE_HEAD_SHA", plan["head_sha"])

    bind()
    core = {"Id": "c" * 64, "Image": "sha256:" + "d" * 64,
            "State": {"Running": True}}
    monkeypatch.setattr(cutover, "inspect", lambda name: core)
    monkeypatch.setattr(cutover, "run", lambda *a, **k: SimpleNamespace(stdout=old_sha))
    monkeypatch.setattr(cutover, "classifier_image_id", lambda image: image)
    monkeypatch.setattr(cutover, "classifier_image_hash", lambda image: old_sha)
    events = []
    images, containers = {"prepared": "images"}, {"prepared": "containers"}

    def verify(e, digest):
        assert e == expected and digest == old_sha
        events.append("verify")

    def prepare(s, run, e, old, new):
        assert (s, run, e, old, new) == (stage, "1234567", expected, old_sha, new_sha)
        events.append("prepare")
        return images, containers

    def phase(label):
        def do(s, run, e, i, c, old, new, backup):
            assert (s, run, e, i, c, old, new, backup) == (
                stage, "1234567", expected, images, containers, old_sha, new_sha, backup_sha)
            events.append(label)
            return 0
        return do

    monkeypatch.setattr(cutover, "verify_classifier_originals", verify)
    monkeypatch.setattr(cutover, "prepare_guarded_classifier_release", prepare)
    monkeypatch.setattr(cutover, "snapshot_classifier_release", phase("snapshot"))
    monkeypatch.setattr(cutover, "switch_guarded_classifier_release", phase("switch"))
    return SimpleNamespace(stage=stage, plan=plan, bind=bind, events=events, core=core)


def test_ordered_entrypoint(entry):
    assert cutover.classifier_release_entrypoint("1234567") == 0
    assert entry.events == ["verify", "prepare", "snapshot", "switch"]


@pytest.mark.parametrize("kind", ["stale", "duplicate", "changed_payload", "core", "head"])
def test_entrypoint_blocks_before_preparation(entry, monkeypatch, kind):
    if kind == "stale":
        entry.plan["audit_epoch"] -= 1800
        entry.bind()
    elif kind == "duplicate":
        entry.bind(json.dumps(entry.plan).replace('"schema": 1', '"schema": 1, "schema": 1').encode())
    elif kind == "changed_payload":
        (entry.stage / cutover.CLASSIFIER).write_bytes(b"tampered")
    elif kind == "core":
        entry.core["Id"] = "e" * 64
    elif kind == "head":
        monkeypatch.setenv("SERVICEIT_B2B_RELEASE_HEAD_SHA", "e" * 40)
    with pytest.raises(cutover.Blocked):
        cutover.classifier_release_entrypoint("1234567")
    assert entry.events == []


def test_snapshot_failure_cannot_switch(entry, monkeypatch):
    def fail(*a):
        raise cutover.Blocked("MOCK_SNAPSHOT_FAILURE")
    monkeypatch.setattr(cutover, "snapshot_classifier_release", fail)
    with pytest.raises(cutover.Blocked, match="MOCK_SNAPSHOT_FAILURE"):
        cutover.classifier_release_entrypoint("1234567")
    assert entry.events == ["verify", "prepare"]


def test_main_explicit_mode_and_partial_mode_fail_closed(entry, monkeypatch):
    monkeypatch.setenv("SERVICEIT_B2B_DEPLOY_RUN_ID", "1234567")
    monkeypatch.setattr(cutover.os, "geteuid", lambda: 10001)
    monkeypatch.setattr(cutover, "classifier_release_entrypoint", lambda run: 17)
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_ENTRY_MODE_INVALID"):
        cutover.main()
    monkeypatch.setenv("SERVICEIT_B2B_RELEASE_MODE", "classifier-v1")
    assert cutover.main() == 17
