"""Offline regression: the guarded B2B cutover must never delete unknown containers."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("b2b_guarded_cutover", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def witness(monkeypatch):
    original, candidates, backups, containers, writes = {}, {}, {}, {}, []
    for index, name in enumerate((cutover.RECEIVER, cutover.WRITER), 1):
        old = {"Id": str(index) * 64, "Image": "sha256:" + str(index) * 64,
               "State": {"Running": True}}
        original[name] = old
        backups[name] = name + "-backup"
        containers[backups[name]] = {**old, "State": {"Running": False}}
        candidates[name] = str(index + 2) * 64
        containers[name] = {"Id": candidates[name], "Image": "sha256:" + str(index + 2) * 64,
                            "State": {"Running": True}}

    def run(argv, **kwargs):
        assert argv[0] == "docker"
        operation = argv[1]
        target = argv[-1] if operation == "inspect" else argv[-2] if operation == "rename" else argv[-1]
        key = target if target in containers else next(
            (key for key, doc in containers.items() if doc["Id"] == target), None)
        if operation == "inspect":
            if key is None:
                if kwargs.get("check", True):
                    raise cutover.Blocked("DOCKER_COMMAND_FAILED")
                return SimpleNamespace(returncode=1, stdout="")
            return SimpleNamespace(returncode=0, stdout=json.dumps([containers[key]]))
        writes.append(tuple(argv))
        assert key is not None
        if operation == "rm":
            del containers[key]
        elif operation == "rename":
            assert argv[-1] not in containers
            containers[argv[-1]] = containers.pop(key)
        elif operation == "start":
            containers[key]["State"]["Running"] = True
        else:
            raise AssertionError(operation)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(cutover, "run", run)
    return original, candidates, backups, containers, writes


def test_rollback_restores_exact_originals(witness):
    original, candidates, backups, containers, writes = witness
    assert cutover.rollback(backups, original, candidates)
    assert set(containers) == set(original)
    for name, old in original.items():
        assert containers[name] == old
    assert {cmd[-1] for cmd in writes if cmd[1] == "rm"} == set(candidates.values())
    assert {cmd[-1] for cmd in writes if cmd[1] == "start"} == {o["Id"] for o in original.values()}


@pytest.mark.parametrize("drift", ["unknown_live", "unknown_candidate", "wrong_backup_id", "wrong_backup_image"])
def test_rollback_refuses_all_writes_on_identity_drift(witness, drift):
    original, candidates, backups, containers, writes = witness
    name = cutover.RECEIVER
    if drift == "unknown_live":
        containers[name]["Id"] = "9" * 64
    elif drift == "unknown_candidate":
        del candidates[name]
    elif drift == "wrong_backup_id":
        containers[backups[name]]["Id"] = "8" * 64
    else:
        containers[backups[name]]["Image"] = "sha256:" + "8" * 64
    assert not cutover.rollback(backups, original, candidates)
    assert writes == []


def test_rollback_restores_when_candidate_was_never_created(witness):
    original, candidates, backups, containers, writes = witness
    name = cutover.RECEIVER
    del candidates[name]
    del containers[name]
    assert cutover.rollback(backups, original, candidates)
    assert containers[name] == original[name]
    assert len([cmd for cmd in writes if cmd[1] == "rm"]) == 1


def test_uncertain_unrecorded_rename_is_not_reported_as_rollback(witness):
    original, candidates, backups, containers, writes = witness
    del backups[cutover.RECEIVER]
    del candidates[cutover.RECEIVER]
    del containers[cutover.RECEIVER]
    assert not cutover.rollback(backups, original, candidates)
    assert writes == []


def test_unmodified_original_is_preserved_during_partial_rollback(witness):
    original, candidates, backups, containers, writes = witness
    name = cutover.RECEIVER
    del containers[backups.pop(name)]
    del candidates[name]
    containers[name] = original[name]
    assert cutover.rollback(backups, original, candidates)
    assert containers[name] == original[name]
    assert all(original[name]["Id"] not in command for command in writes)
