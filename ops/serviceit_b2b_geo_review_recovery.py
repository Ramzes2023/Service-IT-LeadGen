"""One real B2B geography-review recovery candidate, not an executable release.

Only the existing guarded release may invoke apply_recovery after exact-head CI,
live image attestation, a read-only preflight, independent tender-active proof,
and a durable row snapshot/rollback. This module has no CLI or import-time IO.
It never calls CRM add/update or changes research receipts.
"""
from __future__ import annotations

import hashlib
import json

from leadpilot.b2b_github_to_bitrix import exact_duplicate
from leadpilot.bitrix_metadata_audit import validate_webhook
from leadpilot.serviceit_b2b_moscow_geo import check_public_procurement_location
from leadpilot.serviceit_b2b_positive_control import positive_duplicate_control
from leadpilot.serviceit_vps_b2b_bridge import enabled

SOURCE = "B2B-CENTER-4699964"
TENDER = "4699964"


class RecoveryBlocked(RuntimeError):
    pass


def require(condition, code):
    if not condition:
        raise RecoveryBlocked(code)


def _row(connection):
    # Read-only independent transaction, including autocommit connections.
    with connection.transaction():
        connection.execute("SET TRANSACTION READ ONLY")
        require(connection.execute("SHOW transaction_read_only").fetchone()
                == ("on",), "RECOVERY_NOT_READ_ONLY")
        row = connection.execute(
            """SELECT notice_json, completed_at FROM serviceit_vps_b2b_inbox
               WHERE source_id=%s AND state='REVIEW' AND geo_attempts=3
                 AND geo_retry_at IS NULL AND write_started_at IS NULL
                 AND card_id IS NULL AND completed_at IS NOT NULL""",
            (SOURCE,),
        ).fetchone()
    require(row is not None, "RECOVERY_ROW_INELIGIBLE")
    notice, completed_at = row
    if isinstance(notice, str):
        notice = json.loads(notice)
    require(type(notice) is dict and notice.get("source") == "B2B-Center"
            and notice.get("tender_id") == TENDER, "RECOVERY_NOTICE_MISMATCH")
    require(completed_at is not None, "RECOVERY_COMPLETION_MISSING")
    return notice, completed_at


def _fingerprint(notice, completed_at):
    raw = json.dumps([SOURCE, "REVIEW", 3, completed_at.isoformat(), notice],
                     sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preflight(connection, client, webhook, env):
    require(enabled(env, writer=True)
            and env.get("SERVICEIT_B2B_MOSCOW_ONLY_ENABLED") == "YES",
            "RECOVERY_MOSCOW_LIVE_GUARD")
    notice, completed_at = _row(connection)
    require(check_public_procurement_location(notice, client) == "MOSCOW",
            "RECOVERY_GEOGRAPHY_NOT_CONFIRMED")
    base = validate_webhook(webhook)
    require(positive_duplicate_control(client, base), "RECOVERY_DUPLICATE_CONTROL")
    require(exact_duplicate(client, base, SOURCE) == [], "RECOVERY_CRM_NOT_EMPTY")
    return notice, completed_at, _fingerprint(notice, completed_at)


def preflight(connection, client, webhook, env):
    """Emit only a fingerprint for matching a guarded release's saved snapshot."""
    return _preflight(connection, client, webhook, env)[2]


def apply_recovery(connection, client, webhook, env, *, expected_snapshot):
    """Conditional one-row transition; caller must own the existing release gates.

    Recheck live geography and duplicate controls immediately before CAS.
    Preserve the historic attempts; do not touch card IDs or receipts. The
    ordinary writer independently repeats duplicate/geo gates and reserves
    POST_UNCERTAIN before an external write. A prior uncertain POST is ineligible.
    """
    notice, completed_at, fingerprint = _preflight(connection, client, webhook, env)
    require(fingerprint == expected_snapshot, "RECOVERY_SNAPSHOT_DRIFT")
    with connection.transaction():
        row = connection.execute(
            """UPDATE serviceit_vps_b2b_inbox
               SET state='PENDING', completed_at=NULL, geo_retry_at=NULL
               WHERE source_id=%s AND state='REVIEW' AND geo_attempts=3
                 AND geo_retry_at IS NULL AND write_started_at IS NULL
                 AND card_id IS NULL AND completed_at=%s AND notice_json=%s::jsonb
               RETURNING source_id""",
            (SOURCE, completed_at, json.dumps(notice, ensure_ascii=False)),
        ).fetchone()
        require(row == (SOURCE,), "RECOVERY_CAS_FAILED")
    return SOURCE
