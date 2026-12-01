"""No network or real CRM writes: exercise only the exact recovery fences."""
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from ops import serviceit_b2b_geo_review_recovery as recovery


class Result:
    def __init__(self, value):
        self.value = value

    def fetchone(self):
        return self.value


class Connection:
    def __init__(self):
        self.notice = {"source": "B2B-Center", "tender_id": recovery.TENDER}
        self.completed = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.eligible = True
        self.read_only = True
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
            return Result(("on" if self.read_only else "off",))
        if query.startswith("SELECT notice_json"):
            return Result((self.notice, self.completed) if self.eligible else None)
        if query.startswith("UPDATE"):
            return Result((recovery.SOURCE,) if self.cas_ok else None)
        raise AssertionError(query)

    @property
    def writes(self):
        return [call for call in self.calls if call[0].startswith("UPDATE")]


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.setattr(recovery, "enabled", lambda env, writer: True)
    monkeypatch.setattr(recovery, "validate_webhook", lambda webhook: "base")
    monkeypatch.setattr(recovery, "positive_duplicate_control", lambda *args: True)
    monkeypatch.setattr(recovery, "exact_duplicate", lambda *args: [])
    monkeypatch.setattr(recovery, "check_public_procurement_location",
                        lambda *args: "MOSCOW")
    return Connection(), object(), "not-a-real-credential", {
        "SERVICEIT_B2B_MOSCOW_ONLY_ENABLED": "YES",
    }


def test_preflight_has_no_mutation(scenario):
    fingerprint = recovery.preflight(*scenario)
    assert len(fingerprint) == 64
    connection = scenario[0]
    assert not connection.writes
    assert connection.calls[0][0] == "SET TRANSACTION READ ONLY"


def test_recovery_is_exact_compare_and_swap(scenario):
    fingerprint = recovery.preflight(*scenario)
    assert recovery.apply_recovery(*scenario, expected_snapshot=fingerprint) == recovery.SOURCE
    assert len(scenario[0].writes) == 1
    query, params = scenario[0].writes[0]
    assert "SET state='PENDING', completed_at=NULL, geo_retry_at=NULL" in query
    assert "state='REVIEW'" in query
    assert "geo_attempts=3" in query
    assert "write_started_at IS NULL" in query
    assert "card_id IS NULL" in query
    assert "completed_at=%s AND notice_json=%s::jsonb" in query
    assert params[0] == recovery.SOURCE
    assert "geo_attempts=" not in query.split("WHERE")[0]


@pytest.mark.parametrize("decision", ["UNKNOWN", "OUTSIDE", "MIXED"])
def test_non_moscow_never_requeues(scenario, monkeypatch, decision):
    fingerprint = recovery.preflight(*scenario)
    monkeypatch.setattr(recovery, "check_public_procurement_location",
                        lambda *args: decision)
    with pytest.raises(recovery.RecoveryBlocked, match="GEOGRAPHY"):
        recovery.apply_recovery(*scenario, expected_snapshot=fingerprint)
    assert not scenario[0].writes


def test_duplicate_blocks(scenario, monkeypatch):
    fingerprint = recovery.preflight(*scenario)
    monkeypatch.setattr(recovery, "exact_duplicate", lambda *args: [{"id": 29}])
    with pytest.raises(recovery.RecoveryBlocked, match="CRM_NOT_EMPTY"):
        recovery.apply_recovery(*scenario, expected_snapshot=fingerprint)
    assert not scenario[0].writes


def test_snapshot_drift_blocks(scenario):
    fingerprint = recovery.preflight(*scenario)
    scenario[0].notice = dict(scenario[0].notice, subject="changed")
    with pytest.raises(recovery.RecoveryBlocked, match="SNAPSHOT_DRIFT"):
        recovery.apply_recovery(*scenario, expected_snapshot=fingerprint)
    assert not scenario[0].writes


@pytest.mark.parametrize("attribute,code", [
    ("eligible", "ROW_INELIGIBLE"),
    ("read_only", "NOT_READ_ONLY"),
])
def test_preflight_fails_closed(scenario, attribute, code):
    setattr(scenario[0], attribute, False)
    with pytest.raises(recovery.RecoveryBlocked, match=code):
        recovery.preflight(*scenario)
    assert not scenario[0].writes


def test_flag_disabled_blocks(scenario):
    scenario[3]["SERVICEIT_B2B_MOSCOW_ONLY_ENABLED"] = "NO"
    with pytest.raises(recovery.RecoveryBlocked, match="MOSCOW_LIVE_GUARD"):
        recovery.preflight(*scenario)
    assert not scenario[0].calls


def test_changed_row_cas_blocks(scenario):
    fingerprint = recovery.preflight(*scenario)
    scenario[0].cas_ok = False
    with pytest.raises(recovery.RecoveryBlocked, match="CAS_FAILED"):
        recovery.apply_recovery(*scenario, expected_snapshot=fingerprint)
