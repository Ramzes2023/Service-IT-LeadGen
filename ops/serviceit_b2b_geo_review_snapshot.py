"""Versioned private row snapshot and rollback for exact 4699964 recovery.

Candidate only. The existing guarded release controller must attest image,
source and CI, prove tender activity, and persist the snapshot on the VPS
before calling apply_recovery. No import-time IO or automatic rollback.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from ops import serviceit_b2b_geo_review_recovery as recovery

VERSION = "b2b-4699964-row-v1"


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _validate_id(value, pattern, code):
    recovery.require(isinstance(value, str) and re.fullmatch(pattern, value)
                     is not None, code)


def capture_snapshot(connection, *, expected_snapshot, release_sha, run_id):
    """Read the entire eligible row in an explicit read-only transaction."""
    _validate_id(expected_snapshot, r"[a-f0-9]{64}", "SNAPSHOT_FINGERPRINT_INVALID")
    _validate_id(release_sha, r"[a-f0-9]{40}", "SNAPSHOT_RELEASE_SHA_INVALID")
    _validate_id(run_id, r"[0-9]{7,16}", "SNAPSHOT_RUN_ID_INVALID")
    with connection.transaction():
        connection.execute("SET TRANSACTION READ ONLY")
        recovery.require(connection.execute("SHOW transaction_read_only").fetchone()
                         == ("on",), "SNAPSHOT_NOT_READ_ONLY")
        row = connection.execute(
            """SELECT to_jsonb(t), completed_at FROM serviceit_vps_b2b_inbox AS t
               WHERE source_id=%s AND state='REVIEW' AND geo_attempts=3
                 AND geo_retry_at IS NULL AND write_started_at IS NULL
                 AND card_id IS NULL AND completed_at IS NOT NULL""",
            (recovery.SOURCE,),
        ).fetchone()
    recovery.require(row is not None, "SNAPSHOT_ROW_INELIGIBLE")
    original, completed = row
    if isinstance(original, str):
        original = json.loads(original)
    data = {"version": VERSION, "release_sha": release_sha, "run_id": run_id,
            "fingerprint": expected_snapshot, "completed_at": completed.isoformat(),
            "row": original}
    raw = _canonical(data)
    validate_snapshot(raw, expected_digest=_digest(raw),
                      expected_snapshot=expected_snapshot,
                      release_sha=release_sha, run_id=run_id)
    return raw


def validate_snapshot(raw, *, expected_digest, expected_snapshot, release_sha, run_id):
    """Fail closed on version, identity, contents or digest drift."""
    _validate_id(expected_digest, r"[a-f0-9]{64}", "SNAPSHOT_DIGEST_INVALID")
    _validate_id(expected_snapshot, r"[a-f0-9]{64}", "SNAPSHOT_FINGERPRINT_INVALID")
    _validate_id(release_sha, r"[a-f0-9]{40}", "SNAPSHOT_RELEASE_SHA_INVALID")
    _validate_id(run_id, r"[0-9]{7,16}", "SNAPSHOT_RUN_ID_INVALID")
    recovery.require(isinstance(raw, bytes) and _digest(raw) == expected_digest,
                     "SNAPSHOT_DIGEST_DRIFT")
    data = json.loads(raw)
    recovery.require(type(data) is dict and data.get("version") == VERSION
                     and data.get("release_sha") == release_sha
                     and data.get("run_id") == run_id
                     and data.get("fingerprint") == expected_snapshot,
                     "SNAPSHOT_IDENTITY_DRIFT")
    row = data.get("row")
    recovery.require(type(row) is dict and row.get("source_id") == recovery.SOURCE
                     and row.get("state") == "REVIEW" and row.get("geo_attempts") == 3
                     and all(k in row and row[k] is None for k in
                             ("geo_retry_at", "write_started_at", "card_id")),
                     "SNAPSHOT_ROW_INELIGIBLE")
    notice = row.get("notice_json")
    recovery.require(type(notice) is dict and notice.get("source") == "B2B-Center"
                     and notice.get("tender_id") == recovery.TENDER,
                     "SNAPSHOT_NOTICE_DRIFT")
    completed = datetime.fromisoformat(data["completed_at"])
    received = datetime.fromisoformat(row["received_at"])
    recovery.require(completed.tzinfo is not None and received.tzinfo is not None
                     and datetime.fromisoformat(row["completed_at"]) == completed
                     and recovery._fingerprint(notice, completed) == expected_snapshot,
                     "SNAPSHOT_FINGERPRINT_DRIFT")
    return row, completed, received


def persist_snapshot(stage, raw, *, expected_digest, expected_snapshot, release_sha, run_id):
    """Host only: exclusive, private, durable snapshot; never print row data."""
    validate_snapshot(raw, expected_digest=expected_digest,
                      expected_snapshot=expected_snapshot,
                      release_sha=release_sha, run_id=run_id)
    stage = Path(stage)
    directory = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        recovery.require(info.st_uid == os.geteuid()
                         and stat.S_IMODE(info.st_mode) == 0o700,
                         "SNAPSHOT_DIRECTORY_NOT_PRIVATE")
        name = "recovery-" + run_id + "-" + VERSION + ".json"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            recovery.require(_digest(stream.read()) == expected_digest,
                             "SNAPSHOT_READBACK_DRIFT")
        return name
    finally:
        os.close(directory)


def restore_snapshot(connection, client, webhook, env, raw, *,
                     expected_digest, expected_snapshot, release_sha, run_id):
    """Explicit rollback only while still pristine PENDING; never retry a POST.

    Normal writer reserves POST_UNCERTAIN atomically before an external write.
    If that reservation or any other row change wins the race, rollback refuses.
    The caller must attest the same running writer and obtain fresh read-only
    duplicate proof; this function repeats duplicate checks itself.
    """
    row, completed, received = validate_snapshot(
        raw, expected_digest=expected_digest, expected_snapshot=expected_snapshot,
        release_sha=release_sha, run_id=run_id)
    recovery.require(recovery.enabled(env, writer=True)
                     and env.get("SERVICEIT_B2B_MOSCOW_ONLY_ENABLED") == "YES",
                     "ROLLBACK_MOSCOW_LIVE_GUARD")
    base = recovery.validate_webhook(webhook)
    recovery.require(recovery.positive_duplicate_control(client, base),
                     "ROLLBACK_DUPLICATE_CONTROL")
    recovery.require(recovery.exact_duplicate(client, base, recovery.SOURCE) == [],
                     "ROLLBACK_CRM_NOT_EMPTY")
    with connection.transaction():
        changed = connection.execute(
            """UPDATE serviceit_vps_b2b_inbox
               SET state='REVIEW', completed_at=%s
               WHERE source_id=%s AND state='PENDING' AND geo_attempts=3
                 AND geo_retry_at IS NULL AND write_started_at IS NULL
                 AND card_id IS NULL AND completed_at IS NULL
                 AND received_at=%s AND notice_json=%s::jsonb
               RETURNING source_id""",
            (completed, recovery.SOURCE, received,
             json.dumps(row["notice_json"], ensure_ascii=False)),
        ).fetchone()
        recovery.require(changed == (recovery.SOURCE,), "ROLLBACK_CAS_FAILED")
    return recovery.SOURCE
