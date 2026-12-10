"""Offline regression checks for the classifier release plan assembler."""
import hashlib
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "deploy" / "serviceit-vps-b2b-classifier-plan.py"
SPEC = importlib.util.spec_from_file_location("classifier_plan", PATH)
plan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(plan)

OLD, NEW, BACKUP = b"old source", b"new source", b"backup source"
OLD_SHA = hashlib.sha256(OLD).hexdigest()
NOW = 1800000000


def status():
    records = {k: v for k, v in plan.REQUIRED.items() if not k.startswith("B2B_CLASSIFIER_")}
    for i, role in enumerate(plan.ROLES, 1):
        p = f"B2B_CLASSIFIER_{role}_"
        records.update({
            p + "CONTAINER": str(i) * 64, p + "IMAGE": "sha256:" + "a" * 64,
            p + "SOURCE": OLD_SHA, p + "IMAGE_SOURCE": OLD_SHA,
            p + "MATCH_MAIN": "YES", p + "IMAGE_MATCH_RUNNING": "YES",
        })
    return records


def assemble(records=None, **kw):
    if records is None:
        records = status()
    opts = dict(run_id="12345678", head_sha="b" * 40, audit_epoch=NOW,
                old_bytes=OLD, new_bytes=NEW, backup_bytes=BACKUP, now=NOW)
    opts.update(kw)
    return plan.build_plan("\n".join(f"{k}={v}" for k, v in records.items()), **opts)


def test_plan_exact_schema_and_digests():
    result = assemble()
    assert set(result) == {"schema", "run_id", "head_sha", "audit_epoch",
                           "old_sha", "new_sha", "backup_sha", "coordinator", "services"}
    assert result["old_sha"] == OLD_SHA
    assert result["new_sha"] == hashlib.sha256(NEW).hexdigest()
    assert result["backup_sha"] == hashlib.sha256(BACKUP).hexdigest()
    assert set(result["services"]) == {plan.ROLES["WRITER"], plan.ROLES["RECEIVER"]}
    assert result["coordinator"]["container"] == "3" * 64


@pytest.mark.parametrize("key,value", [
    ("B2B_EXACT_INTAKE_PENDING_COUNT", "1"),
    ("B2B_EXACT_INTAKE_POST_UNCERTAIN_COUNT", "1"),
    ("B2B_EXACT_INTAKE_QUEUE_QUIESCENT_SAMPLE", "NO"),
    ("B2B_CLASSIFIER_WRITER_MATCH_MAIN", "NO"),
    ("B2B_CLASSIFIER_RECEIVER_IMAGE_MATCH_RUNNING", "NO"),
    ("B2B_CLASSIFIER_COORDINATOR_IMAGE_SOURCE", "f" * 64),
    ("B2B_CLASSIFIER_RECEIVER_CONTAINER", "2" * 64),
    ("B2B_CLASSIFIER_WRITER_IMAGE", "latest"),
])
def test_fail_closed_audit(key, value):
    records = status()
    records[key] = value
    with pytest.raises(ValueError):
        assemble(records)


@pytest.mark.parametrize("kwargs", [
    {"audit_epoch": NOW - 901}, {"audit_epoch": NOW + 1},
    {"audit_epoch": True}, {"head_sha": "main"}, {"run_id": "../x"},
    {"new_bytes": OLD}, {"backup_bytes": b""}, {"old_bytes": b"wrong"},
])
def test_rejects_bad_binding(kwargs):
    with pytest.raises(ValueError):
        assemble(**kwargs)


def test_duplicate_missing_unexpected():
    records = status()
    raw = "\n".join(f"{k}={v}" for k, v in records.items())
    with pytest.raises(ValueError):
        plan.parse_status(raw + "\nB2B_EXACT_INTAKE_PENDING_COUNT=0")
    with pytest.raises(ValueError):
        plan.parse_status(raw + "\nUNEXPECTED=YES")
    records.pop("B2B_CLASSIFIER_WRITER_CONTAINER")
    with pytest.raises(ValueError):
        assemble(records)
