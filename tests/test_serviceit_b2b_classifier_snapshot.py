"""Offline snapshot gate tests; no Docker, network or real PG."""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("snapshot_gate", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    utility = stage / "serviceit_vps_pg_backup.py"
    data = b"""from pathlib import Path
from contextlib import nullcontext
import re
BACKUPS = Path(__file__).parent
BACKUP_FILE_RE = re.compile(r"svc-it-leadgen-test[.]dump")
def exclusive_backup_lock():
    return nullcontext()
def create_backup():
    archive = BACKUPS / "svc-it-leadgen-test.dump"
    archive.write_bytes(b"PGDMP")
    return archive
def validate_dump(archive):
    assert archive.read_bytes() == b"PGDMP"
"""
    utility.write_bytes(data)
    utility.chmod(0o600)
    expected = {name: (str(i)*64, "sha256:"+str(i+2)*64)
                for i, name in enumerate(cutover.CLASSIFIER_ROLES, 1)}
    images = {name: "sha256:"+str(i+4)*64
              for i, name in enumerate(expected, 1)}
    containers = {name: str(i+6)*64 for i, name in enumerate(expected, 1)}
    events = []
    monkeypatch.setattr(cutover, "inspect", lambda name:
                        {"Id": "f"*64, "State": {"Running": True}})
    monkeypatch.setattr(cutover, "verify_classifier_originals",
                        lambda *args: events.append("original"))
    monkeypatch.setattr(cutover, "verify_classifier_container_candidate",
                        lambda *args: events.append("candidate"))
    monkeypatch.setattr(cutover, "classifier_image_hash", lambda *args: "b"*64)
    monkeypatch.setattr(cutover, "classifier_queue_preflight",
                        lambda *args: events.append("queue"))
    monkeypatch.setattr(cutover, "run", lambda *args, **kw: pytest.fail("unexpected Docker"))
    args = (stage, "1234567", expected, images, containers, "a"*64, "b"*64,
            hashlib.sha256(data).hexdigest())
    return args, events


def test_snapshot_is_private_and_attested_twice(snapshot):
    args, events = snapshot
    result = cutover.snapshot_classifier_release(*args)
    assert result.stat().st_mode & 0o077 == 0
    witness = json.loads(result.read_text())
    assert witness["schema"] == 1
    assert witness["pg_archive_sha256"] == hashlib.sha256(b"PGDMP").hexdigest()
    assert witness["services"][cutover.WRITER]["original_id"] == args[2][cutover.WRITER][0]
    assert events == ["original", "candidate", "candidate", "queue"] * 2
    with pytest.raises(cutover.Blocked, match="SNAPSHOT_ALREADY_EXISTS"):
        cutover.snapshot_classifier_release(*args)


def test_wrong_backup_source_blocks_before_execution(snapshot):
    args, events = snapshot
    with pytest.raises(cutover.Blocked, match="BACKUP_UTILITY_DRIFT"):
        cutover.snapshot_classifier_release(*args[:-1], "0"*64)
    assert not events
    assert not list(args[0].glob("*.dump"))


def test_queue_drift_after_archive_blocks_witness(snapshot, monkeypatch):
    args, events = snapshot
    def queue(*unused):
        if events.count("queue"):
            raise cutover.Blocked("QUEUE_CHANGED")
        events.append("queue")
    monkeypatch.setattr(cutover, "classifier_queue_preflight", queue)
    with pytest.raises(cutover.Blocked, match="QUEUE_CHANGED"):
        cutover.snapshot_classifier_release(*args)
    assert list(args[0].glob("*.dump"))
    assert not list(args[0].glob("rollback-*.json"))
