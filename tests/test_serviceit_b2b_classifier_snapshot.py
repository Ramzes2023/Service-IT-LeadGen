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


@pytest.fixture
def coordinator_snapshot(snapshot, tmp_path, monkeypatch):
    args, events = snapshot
    stage = args[0]
    home = tmp_path / "home"
    config = home / "serviceit" / "config"
    config.mkdir(parents=True)
    monkeypatch.setattr(cutover.Path, "home", lambda: home)
    original_image = "sha256:" + "c"*64
    candidate_image = "sha256:" + "d"*64
    def pin(image):
        return ('services:\n  coordinator:\n    image: "' + image
                + '"\n    pull_policy: never\n').encode("ascii")
    old, new = pin(original_image), pin(candidate_image)
    for path, data in (
        (stage / "coordinator-pin-original.yml", old),
        (stage / "coordinator-pin-candidate.yml", new),
        (config / "native-five-minute-core-image.compose.yml", old),
    ):
        path.write_bytes(data)
        path.chmod(0o600)
    monkeypatch.setattr(cutover, "_verify_classifier_originals",
                        lambda *args: events.append("core-original"))
    monkeypatch.setattr(cutover, "classifier_image_id", lambda ref: ref)
    monkeypatch.setattr(cutover, "_attest_classifier_coordinator_compose_for_promotion",
                        lambda *args: events.append("compose"))
    witness = {"schema": 1, "original_id": "f"*64,
               "original_image": original_image, "candidate_image": candidate_image,
               "original_pin_sha256": hashlib.sha256(old).hexdigest(),
               "candidate_pin_sha256": hashlib.sha256(new).hexdigest()}
    return args, events, witness, config


def test_joint_snapshot_binds_core_pin_and_images(coordinator_snapshot):
    args, events, pin, _ = coordinator_snapshot
    result = cutover.snapshot_classifier_release(*args, coordinator_witness=pin)
    witness = json.loads(result.read_text())
    assert witness["schema"] == 2
    assert witness["coordinator_pin"] == pin
    assert witness["pg_archive_sha256"] == hashlib.sha256(b"PGDMP").hexdigest()
    assert events.count("core-original") == 2
    assert events.count("compose") == 2
    # The old switch must fail before any Docker operation.
    with pytest.raises(cutover.Blocked, match="SWITCH_MANIFEST_DRIFT"):
        cutover.switch_guarded_classifier_release(*args)


@pytest.mark.parametrize("filename", ["coordinator-pin-original.yml",
                                     "coordinator-pin-candidate.yml"])
def test_joint_snapshot_rejects_staged_pin_drift(coordinator_snapshot, filename):
    args, events, pin, _ = coordinator_snapshot
    (args[0] / filename).write_bytes(b"unexpected")
    with pytest.raises(cutover.Blocked, match="SNAPSHOT_CORE_PIN_DRIFT"):
        cutover.snapshot_classifier_release(*args, coordinator_witness=pin)
    assert not list(args[0].glob("*.dump"))


def test_joint_snapshot_rejects_core_id_mismatch(coordinator_snapshot):
    args, events, pin, _ = coordinator_snapshot
    pin["original_id"] = "e"*64
    with pytest.raises(cutover.Blocked, match="SNAPSHOT_CORE_WITNESS_ID_DRIFT"):
        cutover.snapshot_classifier_release(*args, coordinator_witness=pin)
    assert not list(args[0].glob("*.dump"))


def test_joint_snapshot_rejects_live_pin_drift_after_archive(coordinator_snapshot, monkeypatch):
    args, events, pin, config = coordinator_snapshot
    def queue(*unused):
        (config / "native-five-minute-core-image.compose.yml").write_bytes(b"changed")
    monkeypatch.setattr(cutover, "classifier_queue_preflight", queue)
    with pytest.raises(cutover.Blocked, match="SNAPSHOT_CORE_PIN_DRIFT"):
        cutover.snapshot_classifier_release(*args, coordinator_witness=pin)
    assert list(args[0].glob("*.dump"))
    assert not list(args[0].glob("rollback-*.json"))


def test_joint_snapshot_blocks_compose_drift_after_archive(coordinator_snapshot, monkeypatch):
    args, events, pin, _ = coordinator_snapshot
    def compose(*unused):
        if events.count("compose"):
            raise cutover.Blocked("COMPOSE_ORIGINAL_DRIFT")
        events.append("compose")
    monkeypatch.setattr(cutover, "_attest_classifier_coordinator_compose_for_promotion",
                        compose)
    with pytest.raises(cutover.Blocked, match="COMPOSE_ORIGINAL_DRIFT"):
        cutover.snapshot_classifier_release(*args, coordinator_witness=pin)
    assert list(args[0].glob("*.dump"))
    assert not list(args[0].glob("rollback-*.json"))


@pytest.mark.parametrize("failure", [None, "pin", "duplicate", "snapshot"])
def test_joint_prepare_is_inactive_and_orders_all_gates(tmp_path, monkeypatch, failure):
    roles = (cutover.RECEIVER, cutover.WRITER, cutover.CORE)
    expected = {name: (str(i)*64, "sha256:"+str(i+3)*64)
                for i, name in enumerate(roles, 1)}
    images = {name: "sha256:"+str(i+6)*64 for i, name in enumerate(roles, 1)}
    old, new, backup = "a"*64, "b"*64, "c"*64
    pin = {"schema": 1}
    calls = []
    manifest = tmp_path / "rollback-1234567.json"

    def verify(e, digest, role_map):
        assert e == expected and digest == old and set(role_map) == set(roles)
        calls.append("original")

    def queue(*args):
        assert args == expected[cutover.WRITER]
        calls.append("queue")

    def build(stage, run_id, e, old_sha, new_sha):
        assert (stage, run_id, e, old_sha, new_sha) == (tmp_path, "1234567", expected, old, new)
        calls.append("build")
        return images

    def probe(*args):
        assert args == (*expected[cutover.WRITER], images[cutover.WRITER])
        calls.append("probe")

    def witness(*args):
        assert args == (tmp_path, expected[cutover.CORE], images[cutover.CORE], old, new)
        calls.append("pin")
        if failure == "pin":
            raise cutover.Blocked("PIN_FAILED")
        return pin

    def create(name, run_id, cid, iid, candidate):
        assert run_id == "1234567" and (cid, iid) == expected[name]
        assert candidate == images[name] and name != cutover.CORE
        calls.append(name)
        return ("d" if name == cutover.RECEIVER or failure == "duplicate" else "e")*64

    def snapshot(stage, run_id, workers, worker_images, containers,
                 old_sha, new_sha, backup_sha, *, coordinator_witness):
        assert (stage, run_id, old_sha, new_sha, backup_sha) == (tmp_path, "1234567", old, new, backup)
        assert workers == {name: expected[name] for name in roles[:2]}
        assert worker_images == {name: images[name] for name in roles[:2]}
        assert containers == {roles[0]: "d"*64, roles[1]: "e"*64}
        assert coordinator_witness is pin
        calls.append("snapshot")
        if failure == "snapshot":
            raise cutover.Blocked("SNAPSHOT_FAILED")
        return manifest

    for name, func in (
        ("_verify_classifier_originals", verify),
        ("classifier_queue_preflight", queue),
        ("prepare_classifier_three_service_candidates", build),
        ("candidate_source_probe", probe),
        ("prepare_classifier_coordinator_pin_witness", witness),
        ("create_classifier_container_candidate", create),
        ("snapshot_classifier_release", snapshot),
    ):
        monkeypatch.setattr(cutover, name, func)

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected direct Docker, pin promotion or live switch")

    for name in ("run", "transition_classifier_coordinator_pin", "switch_guarded_classifier_release"):
        monkeypatch.setattr(cutover, name, unexpected)
    args = (tmp_path, "1234567", expected, old, new, backup)
    if failure:
        with pytest.raises(cutover.Blocked):
            cutover.prepare_guarded_classifier_three_service_release(*args)
    else:
        assert cutover.prepare_guarded_classifier_three_service_release(*args) == (
            images, {roles[0]: "d"*64, roles[1]: "e"*64}, manifest)
    sequence = ["original", "queue", "build", "probe", "pin", *roles[:2], "snapshot"]
    assert calls == sequence[:{"pin": 5, "duplicate": 7, "snapshot": 8, None: 8}[failure]]
