"""Offline exact-ID B2B switch tests: no Docker socket, PG, network or CRM."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("classifier_switch", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def release(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    folder = tmp_path / "serviceit" / "backups"
    folder.mkdir(parents=True, mode=0o700)
    archive = folder / "svc-it-leadgen-20261206T000000Z-abcd1234.dump"
    archive.write_bytes(b"PGDMPtest")
    archive.chmod(0o600)
    monkeypatch.setattr(cutover.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cutover.time, "sleep", lambda _: None)
    run_id = "1234567"
    expected, images, candidates, objects = {}, {}, {}, {}
    backups, staged = {}, {}
    for i, name in enumerate(cutover.CLASSIFIER_ROLES, 1):
        expected[name] = (str(i)*64, "sha256:"+str(i)*64)
        images[name] = "sha256:"+str(i+2)*64
        candidates[name] = str(i+4)*64
        backups[name] = name.removesuffix("-1")+"-rollback-"+run_id
        staged[name] = name.removesuffix("-1")+"-classifier-candidate-"+run_id
        for ident, image, key, running in (
            (*expected[name], name, True), (candidates[name], images[name], staged[name], False)
        ):
            objects[ident] = {"Id": ident, "Image": image, "Name": "/"+key,
                              "State": {"Running": running, "Restarting": False}}
    core_id = "f"*64
    witness = {"schema": 1, "run_id": run_id,
               "created_utc_epoch": int(cutover.time.time()),
               "old_classifier_sha256": "a"*64, "new_classifier_sha256": "b"*64,
               "backup_utility_sha256": "c"*64, "coordinator_id": core_id,
               "pg_archive": archive.name,
               "pg_archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
               "services": {name: {"original_id": expected[name][0],
                                   "original_image": expected[name][1],
                                   "rollback_name": backups[name],
                                   "candidate_id": candidates[name],
                                   "candidate_image": images[name]}
                            for name in expected}}
    manifest = stage / ("rollback-"+run_id+".json")
    manifest.write_text(json.dumps(witness))
    manifest.chmod(0o600)
    events = []
    fault = {"queue": False, "rename": False, "start": False}

    def inspect(ident):
        if ident == cutover.CORE:
            return {"Id": core_id, "State": {"Running": True}}
        return copy.deepcopy(objects[ident])

    def run(argv, **kwargs):
        op = argv[1]
        if op == "ps":
            return SimpleNamespace(stdout="\n".join(
                ident+" "+obj["Name"][1:] for ident, obj in objects.items()))
        if op == "exec":
            return SimpleNamespace(stdout="b"*64)
        events.append((op, *argv[2:]))
        if op == "stop":
            objects[argv[-1]]["State"]["Running"] = False
        elif op == "start":
            objects[argv[-1]]["State"]["Running"] = True
            if fault["start"] and argv[-1] == candidates[cutover.WRITER]:
                raise cutover.Blocked("MOCK_WRITER_START_RESULT_UNCERTAIN")
        elif op == "rename":
            ident, name = argv[2:]
            assert all(obj["Name"] != "/"+name for obj in objects.values())
            objects[ident]["Name"] = "/"+name
            if fault["rename"] and ident == candidates[cutover.RECEIVER] and name == cutover.RECEIVER:
                raise cutover.Blocked("MOCK_RENAME_RESULT_UNCERTAIN")
        else:
            pytest.fail("unexpected Docker mutation: "+op)
        return SimpleNamespace(stdout="")

    def queue(*args, running=True):
        events.append(("queue", running))
        assert objects[expected[cutover.WRITER][0]]["State"]["Running"] is running
        if not running and fault["queue"]:
            raise cutover.Blocked("MOCK_QUEUE_CHANGED")

    monkeypatch.setattr(cutover, "inspect", inspect)
    monkeypatch.setattr(cutover, "run", run)
    monkeypatch.setattr(cutover, "classifier_queue_preflight", queue)
    monkeypatch.setattr(cutover, "verify_classifier_originals", lambda *a: None)
    monkeypatch.setattr(cutover, "verify_classifier_container_candidate", lambda *a: None)
    monkeypatch.setattr(cutover, "classifier_image_hash", lambda *a: "b"*64)
    monkeypatch.setattr(cutover, "check_receiver", lambda: events.append(("health",)))
    return SimpleNamespace(args=(stage, run_id, expected, images, candidates,
                                 "a"*64, "b"*64, "c"*64),
                           expected=expected, candidates=candidates, objects=objects,
                           backups=backups, staged=staged, events=events,
                           fault=fault, archive=archive)


def assert_originals_restored(r):
    for name, (old_id, _) in r.expected.items():
        assert r.objects[old_id]["Name"] == "/"+name
        assert r.objects[old_id]["State"]["Running"]
        new = r.objects[r.candidates[name]]
        assert new["Name"] == "/"+r.staged[name]
        assert not new["State"]["Running"]
    assert not any(e[0] == "rm" for e in r.events)


def test_switch_fences_intake_before_writer_and_rechecks_queue(release):
    r = release
    assert cutover.switch_guarded_classifier_release(*r.args) == 0
    stops = [e[-1] for e in r.events if e[0] == "stop"]
    starts = [e[-1] for e in r.events if e[0] == "start"]
    assert stops == [r.expected[n][0] for n in (cutover.RECEIVER, cutover.WRITER)]
    assert starts == [r.candidates[n] for n in (cutover.RECEIVER, cutover.WRITER)]
    assert r.events.index(("queue", False)) < r.events.index(("start", starts[0]))
    assert r.events.count(("queue", False)) == 2
    for name, (old_id, _) in r.expected.items():
        assert r.objects[old_id]["Name"] == "/"+r.backups[name]
        assert not r.objects[old_id]["State"]["Running"]
        assert r.objects[r.candidates[name]]["Name"] == "/"+name
        assert r.objects[r.candidates[name]]["State"]["Running"]


@pytest.mark.parametrize("fault", ["queue", "rename", "start"])
def test_failed_switch_restores_exact_originals_without_deleting_candidates(release, fault, capsys):
    r = release
    r.fault[fault] = True
    assert cutover.switch_guarded_classifier_release(*r.args) == 2
    assert_originals_restored(r)
    if fault == "queue":
        assert not any(e[0] == "start" and e[-1] in r.candidates.values() for e in r.events)
    assert "B2BLIVE_ROLLBACK=YES" in capsys.readouterr().out


def test_unknown_reserved_name_blocks_before_lifecycle_actions(release):
    r = release
    r.objects["e"*64] = {"Id": "e"*64, "Name": "/"+r.backups[cutover.RECEIVER]}
    with pytest.raises(cutover.Blocked, match="SWITCH_UNKNOWN_CONTAINER"):
        cutover.switch_guarded_classifier_release(*r.args)
    assert not r.events


def test_changed_archive_blocks_before_lifecycle_actions(release):
    r = release
    r.archive.write_bytes(b"PGDMPchanged")
    with pytest.raises(cutover.Blocked, match="SWITCH_ARCHIVE_DRIFT"):
        cutover.switch_guarded_classifier_release(*r.args)
    assert not r.events


def joint_switch_args(release, monkeypatch):
    stage, run_id, expected, images, containers, old, new, backup = release.args
    expected = dict(expected)
    images = dict(images)
    expected[cutover.CORE] = ("f"*64, "sha256:"+"e"*64)
    images[cutover.CORE] = "sha256:"+"d"*64
    manifest = stage / ("rollback-"+run_id+".json")
    witness = json.loads(manifest.read_text())
    witness["schema"] = 2
    witness["coordinator_pin"] = {
        "schema": 1, "original_id": expected[cutover.CORE][0],
        "original_image": expected[cutover.CORE][1],
        "candidate_image": images[cutover.CORE],
        "original_pin_sha256": "1"*64, "candidate_pin_sha256": "2"*64,
    }
    manifest.write_text(json.dumps(witness))
    monkeypatch.setattr(cutover, "attest_classifier_snapshot_coordinator",
                        lambda *a: release.events.append(("core-attest",)))
    monkeypatch.setattr(cutover, "_attest_classifier_coordinator_compose_for_promotion",
                        lambda *a: release.events.append(("compose-attest",)))
    return (stage, run_id, expected, images, containers, old, new, backup), manifest


def test_joint_switch_attests_schema_two_without_mutations(release, monkeypatch):
    args, manifest = joint_switch_args(release, monkeypatch)
    assert cutover.attest_guarded_classifier_three_service_switch(*args) == json.loads(
        manifest.read_text())
    assert release.events == [("core-attest",), ("compose-attest",),
                              ("queue", True), ("core-attest",), ("compose-attest",)]
    assert_originals_restored(release)
    # The existing active-capable worker-only function must not accept schema 2.
    with pytest.raises(cutover.Blocked, match="SWITCH_MANIFEST_DRIFT"):
        cutover.switch_guarded_classifier_release(*release.args)


@pytest.mark.parametrize("drift", ["core_id", "candidate_image", "archive", "duplicate"])
def test_joint_switch_blocks_drift_before_any_probes(release, monkeypatch, drift):
    args, manifest = joint_switch_args(release, monkeypatch)
    witness = json.loads(manifest.read_text())
    if drift == "core_id":
        witness["coordinator_pin"]["original_id"] = "9"*64
    elif drift == "candidate_image":
        witness["coordinator_pin"]["candidate_image"] = "sha256:"+"8"*64
    elif drift == "archive":
        release.archive.write_bytes(b"PGDMPchanged")
    manifest.write_text(json.dumps(witness))
    if drift == "duplicate":
        manifest.write_text(manifest.read_text().replace('"schema": 2',
                            '"schema": 2, "schema": 2', 1))
    with pytest.raises(cutover.Blocked):
        cutover.attest_guarded_classifier_three_service_switch(*args)
    assert not release.events
