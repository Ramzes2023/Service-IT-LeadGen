"""Offline coverage of versioned exact-row snapshot and rollback fences."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json

import pytest

from ops import serviceit_b2b_geo_review_recovery as recovery
from ops import serviceit_b2b_geo_review_snapshot as snapshot

RUN = "46614980755"
SHA = "a" * 40


class Result:
    def __init__(self, value):
        self.value = value

    def fetchone(self):
        return self.value


class Connection:
    def __init__(self):
        self.completed = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        self.received = datetime(2026, 11, 30, 11, 0, tzinfo=timezone.utc)
        self.row = dict(source_id=recovery.SOURCE, state="REVIEW", geo_attempts=3,
                        geo_retry_at=None, write_started_at=None, card_id=None,
                        completed_at=self.completed.isoformat(),
                        received_at=self.received.isoformat(),
                        notice_json=dict(source="B2B-Center", tender_id=recovery.TENDER))
        self.readonly = True
        self.eligible = True
        self.cas_ok = True
        self.calls = []

    @contextmanager
    def transaction(self):
        yield

    def execute(self, query, params=()):
        query = " ".join(query.split())
        self.calls.append((query, params))
        if query == "SET TRANSACTION READ ONLY":
            return Result(None)
        if query == "SHOW transaction_read_only":
            return Result(("on" if self.readonly else "off",))
        if query.startswith("SELECT to_jsonb"):
            return Result((self.row, self.completed) if self.eligible else None)
        if query.startswith("UPDATE"):
            return Result((recovery.SOURCE,) if self.cas_ok else None)
        raise AssertionError(query)

    @property
    def writes(self):
        return [call for call in self.calls if call[0].startswith("UPDATE")]


@pytest.fixture
def scenario(monkeypatch):
    connection = Connection()
    fingerprint = recovery._fingerprint(connection.row["notice_json"],
                                        connection.completed)
    args = dict(expected_snapshot=fingerprint, release_sha=SHA, run_id=RUN)
    raw = snapshot.capture_snapshot(connection, **args)
    args["expected_digest"] = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(recovery, "enabled", lambda *a, **k: True)
    monkeypatch.setattr(recovery, "validate_webhook", lambda x: "base")
    monkeypatch.setattr(recovery, "positive_duplicate_control", lambda *a: True)
    monkeypatch.setattr(recovery, "exact_duplicate", lambda *a: [])
    return connection, raw, args


def test_snapshot_contains_full_original_and_no_writes(scenario):
    con, raw, args = scenario
    assert json.loads(raw)["row"] == con.row
    assert json.loads(raw)["version"] == snapshot.VERSION
    assert con.calls[0][0] == "SET TRANSACTION READ ONLY"
    assert not con.writes


def test_persist_private_and_exclusive(scenario, tmp_path):
    _, raw, args = scenario
    tmp_path.chmod(0o700)
    filename = snapshot.persist_snapshot(tmp_path, raw, **args)
    path = tmp_path / filename
    assert path.read_bytes() == raw
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        snapshot.persist_snapshot(tmp_path, raw, **args)


def test_refuse_nonprivate_directory(scenario, tmp_path):
    _, raw, args = scenario
    tmp_path.chmod(0o755)
    with pytest.raises(recovery.RecoveryBlocked, match="DIRECTORY_NOT_PRIVATE"):
        snapshot.persist_snapshot(tmp_path, raw, **args)
    assert not list(tmp_path.iterdir())


def test_refuse_symlink_directory(scenario, tmp_path):
    _, raw, args = scenario
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(private, target_is_directory=True)
    with pytest.raises(OSError):
        snapshot.persist_snapshot(link, raw, **args)
    assert not list(private.iterdir())


@pytest.mark.parametrize("key,value", [
    ("expected_digest", "b" * 64), ("expected_snapshot", "b" * 64),
    ("release_sha", "b" * 40), ("run_id", "46614980756"),
])
def test_snapshot_refuses_drift(scenario, key, value):
    _, raw, args = scenario
    with pytest.raises(recovery.RecoveryBlocked):
        snapshot.validate_snapshot(raw, **dict(args, **{key: value}))


@pytest.mark.parametrize("flag,code", [
    ("readonly", "NOT_READ_ONLY"), ("eligible", "ROW_INELIGIBLE"),
])
def test_capture_guard(scenario, flag, code):
    con, _, args = scenario
    setattr(con, flag, False)
    args.pop("expected_digest")
    with pytest.raises(recovery.RecoveryBlocked, match=code):
        snapshot.capture_snapshot(con, **args)
    assert not con.writes


def rollback(scenario):
    con, raw, args = scenario
    return snapshot.restore_snapshot(
        con, object(), "fake", {"SERVICEIT_B2B_MOSCOW_ONLY_ENABLED": "YES"},
        raw, **args)


def test_rollback_only_pristine_pending(scenario):
    con, _, _ = scenario
    assert rollback(scenario) == recovery.SOURCE
    assert len(con.writes) == 1
    query, params = con.writes[0]
    assert "SET state='REVIEW', completed_at=%s" in query
    assert "state='PENDING'" in query
    assert "write_started_at IS NULL" in query
    assert "card_id IS NULL" in query
    assert "completed_at IS NULL" in query
    assert "received_at=%s AND notice_json=%s::jsonb" in query
    assert "geo_attempts=3" in query
    assert params[0] == con.completed
    assert params[1] == recovery.SOURCE
    assert "geo_attempts" not in query.split("WHERE")[0]


def test_rollback_refuses_changed_row_or_reservation(scenario):
    con, _, _ = scenario
    con.cas_ok = False
    with pytest.raises(recovery.RecoveryBlocked, match="ROLLBACK_CAS_FAILED"):
        rollback(scenario)


def test_rollback_refuses_existing_card(scenario, monkeypatch):
    con, _, _ = scenario
    monkeypatch.setattr(recovery, "exact_duplicate", lambda *a: [29])
    with pytest.raises(recovery.RecoveryBlocked, match="CRM_NOT_EMPTY"):
        rollback(scenario)
    assert not con.writes


def test_rollback_refuses_missing_positive_control(scenario, monkeypatch):
    con, _, _ = scenario
    monkeypatch.setattr(recovery, "positive_duplicate_control", lambda *a: False)
    with pytest.raises(recovery.RecoveryBlocked, match="DUPLICATE_CONTROL"):
        rollback(scenario)
    assert not con.writes
