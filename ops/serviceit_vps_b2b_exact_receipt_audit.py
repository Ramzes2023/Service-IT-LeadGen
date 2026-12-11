"""B2B-only diagnostic: no writes, replay, source fetch or model call."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys

TARGETS = (
    4677923, 4679263, 4677837, 4674919, 4693159, 4692643, 4692350, 4693220,
    4693314, 4692011, 4694125, 4691253, 4692609, 4694316, 4694239, 4695984,
    4695818, 4695788, 4698172, 4697951, 4698918, 4698801, 4698674, 4698671,
    4698602, 4698551, 4698506, 4694223, 4698347, 4699164, 4699157, 4699030,
    4699678, 4699245, 4699989, 4698344,
    4700352, 4700573, 4700536, 4700472, 4700366,
    4700988, 4700941, 4701037, 4701022, 4701015, 4700929, 4700919,
    4701187, 4701186, 4701184, 4701183,
    4699964,
    # Authenticated Dec 1-2 mail: five live intake candidates plus non-IT control.
    4702375, 4703105, 4702226, 4705333, 4704932, 4695282,
    # Authenticated Dec 2 afternoon mail, including market-study control.
    58011, 4705789, 4705478, 4705519,
    4706462, 4704185, 4706517, 4706417, 4706373, 4706202, 4705955,
    4706785, 4706567, 4705855, 4706680,
    4707348, 4706858, 4706853, 4706844, 4707014,
    4665677, 4705709, 4707483, 4708328,
    # Dec 3 evening: market-study ID is a diagnostic control only.
    4708768, 58036, 4708593,
    # Authenticated Dec 4 13:02 MSK notice; diagnostic only, never replay.
    4709688, 4709618,
    # Authenticated Dec 4 16:01 MSK digest; diagnostics only, no replay.
    4708392, 4710174, 4710010, 4710033, 4710057,
    # Authenticated Dec 4 19:01 MSK digest; diagnostics only, no replay.
    4710563, 4710482, 4710451,
    # Authenticated Dec 7 procedure invitation; diagnostic only, never replay.
    4707911,
    # Authenticated Dec 7 16:02 MSK digest; diagnostics only, no replay.
    4712133, 4711986, 4711980, 4711510, 4711878, 4711789, 4711767,
    # Authenticated Dec 7 19:01 MSK digest; diagnostics only, no replay.
    4712468, 4712424, 4712335,
    # Authenticated Dec 8 10:05/10:39 MSK notices; diagnostics only, no replay.
    4712522, 4712754, 4711668,
    # Authenticated Dec 8 12:17/13:03 MSK notices; diagnostics only, no replay.
    4709610, 4711087, 4713132,
    # Authenticated Dec 8 16:01/19:01 MSK digests; diagnostics only, no replay.
    4713993, 4713251, 4713869, 4713371,
    4714486, 4713959, 4714117, 4714196, 4714187,
    # Dec 9 Gmail notices; diagnostic only, never replay.
    4714624, 4712441, 4714521, 4714899, 4712842,
    4713917, 4715126, 4716075, 4714517, 4716219,
    # Authenticated Dec 10 13:02 MSK digest; diagnostic only, never replay.
    4717505, 4717450, 4717371, 4717402,
    4717319, 4717287, 4716920,
    # Authenticated Dec 10 16:01 MSK digest; diagnostic only, never replay.
    4718019, 4717996, 4717994, 4717776,
    4717650, 4717626, 4713362,
    # Authenticated Dec 10 19:01 MSK digest; diagnostic only, never replay.
    4718257, 4718248, 4718065, 4718233,
    4718085, 58080, 4717477,
    # Authenticated Dec 11 10:06 MSK digest; diagnostic only, never replay.
    4718553, 4718270,
    # Authenticated Dec 11 11:50 MSK invitation; diagnostic only, never replay.
    4716804, 4717192,
    # Authenticated Dec 11 13:01/16:01/19:02 MSK digests; diagnostic only, never replay.
    4700070, 4718843, 4718716,
    4719546, 4719479,
    4719745, 4719249, 4719698,
)
STATES = frozenset(("ABSENT", "PENDING", "POST_UNCERTAIN", "VERIFIED", "EXISTING",
                    "REVIEW", "RESERVED", "WRITE_INTENT", "NO_CHANGE", "CONFLICT",
                    "UNCERTAIN", "NONE", "YES", "NO"))
def exact_file(name, expected):
    path = Path("/app/leadpilot") / name
    return bool(re.fullmatch(r"[0-9a-f]{64}", expected or "") and path.is_file()
                and hashlib.sha256(path.read_bytes()).hexdigest() == expected)


def writer():
    """Run only inside the separate B2B writer; its duplicate probe is proven live."""
    emit("WRITER_START", "YES")
    exact = len(sys.argv) == 3 and exact_file("serviceit_vps_b2b_bridge.py", sys.argv[2])
    emit("WRITER_SHA_MATCH", "YES" if exact else "NO")
    if not exact:
        return 2
    import httpx
    from leadpilot.serviceit_vps_pg_queue import secret_file
    from leadpilot.serviceit_vps_b2b_bridge import exact_duplicate, positive_duplicate_control, validate_webhook
    emit("WRITER_IMPORTS", "YES")
    base = validate_webhook(secret_file(dict(os.environ), "SERVICEIT_BITRIX_WEBHOOK"))
    complete = True
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=12) as client:
        if not positive_duplicate_control(client, base):
            emit("DUPLICATE_CONTROL", "NO")
            return 2
        emit("DUPLICATE_CONTROL", "YES")
        for tender in TARGETS:
            label = f"TENDER_{tender}_"
            try:
                matches = exact_duplicate(client, base, f"B2B-CENTER-{tender}")
                emit(label+"CRM_COUNT", len(matches))
                if len(matches) == 1:
                    emit(label+"CRM_CARD", int(matches[0]["id"]))
            except Exception:
                complete = False
                emit(label+"CRM_DUPLICATE_READ_COMPLETE", "NO")
    emit("WRITER_CRM_READ_COMPLETE", "YES" if complete else "NO")
    emit("WRITER_CRM_WRITES", 0)
    return 0 if complete else 2


def emit(key, value):
    raw = str(value)
    if not re.fullmatch(r"[A-Z0-9_]{1,80}", key):
        raise ValueError("UNSAFE_KEY")
    if raw not in STATES and not re.fullmatch(r"[0-9]{1,10}", raw):
        raise ValueError("UNSAFE_VALUE")
    print("B2B_EXACT_" + key + "=" + raw, flush=True)


def proof(fields, salt, digest, compute):
    if fields is None and salt is None and digest is None:
        return "NONE"
    try:
        if len(bytes(salt)) != 16 or len(bytes(digest)) != 32:
            return "NO"
        return "YES" if hmac.compare_digest(compute(fields, bytes(salt)), bytes(digest)) else "NO"
    except Exception:
        return "NO"


def revision_proof(current, source, revision, compute):
    """A later receipt is evidence only if source and both digests agree."""
    saved, fields, salt, digest = revision
    return (source_matches(source, saved) and
            proof(fields, salt, digest, compute) == "YES" and
            proof(current, salt, digest, compute) == "YES" and
            fields == current)


def v37_patch_digest(fields, salt):
    # V37 worker canonical JSON checksum, not a full V11 dossier digest.
    if type(fields) is not dict or not fields or type(salt) is not bytes or len(salt) != 16:
        raise ValueError("INVALID_PATCH")
    raw = json.dumps(fields, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(salt + raw).digest()


def v37_patch_proof(item, source, revision, decision_key):
    """Verify only the latest signed patch's own keys, never imply full dossier proof."""
    saved, fields, salt, digest = revision
    if not source_matches(source, saved) or proof(fields, salt, digest, v37_patch_digest) != "YES":
        return False
    if any(key not in item for key in fields):
        return False
    projected = {key: item[key] for key in fields}
    # The production V37 readback allows null for an explicitly emptied decision.
    if fields.get(decision_key) == "" and projected.get(decision_key) is None:
        projected[decision_key] = ""
    return projected == fields and proof(projected, salt, digest, v37_patch_digest) == "YES"


def source_matches(source, saved):
    if not isinstance(source, str) or not re.fullmatch(r"B2B-CENTER-[0-9]{5,12}", source):
        return False
    if not isinstance(saved, str) or not re.fullmatch(r"[0-9a-f]{64}", saved):
        return False
    return hmac.compare_digest(hashlib.sha256(source.encode("ascii")).hexdigest(), saved)


def v11_prerequisites(conn, card):
    """Mirror the V11 selector's two predecessor gates; no writes or secrets."""
    checks = (
        ("serviceit_vps_b2b_dossier_v10_receipts",
         """SELECT EXISTS (
               SELECT 1 FROM serviceit_vps_b2b_dossier_v10_receipts
               WHERE card_id=%s AND status='VERIFIED')"""),
        ("serviceit_vps_native_receipts",
         """SELECT EXISTS (
               SELECT 1 FROM serviceit_vps_native_receipts
               WHERE card_id=%s AND namespace='B2B_RESEARCH_V4'
                 AND status IN ('VERIFIED','HOLD'))"""),
    )
    results = []
    for table, sql in checks:
        if not conn.execute("SELECT to_regclass(%s)", ("public."+table,)).fetchone()[0]:
            results.append("NONE")
        else:
            results.append("YES" if conn.execute(sql, (card,)).fetchone()[0] else "NO")
    return tuple(results)


def native_init_trace(conn, card):
    """Read only fixed metadata; never expose actual field names or digests."""
    result = {}
    if conn.execute("SELECT to_regclass(%s)", ("public.serviceit_vps_new_cards",)).fetchone()[0]:
        row = conn.execute(
            "SELECT status,attempts FROM serviceit_vps_new_cards WHERE card_id=%s",
            (card,),
        ).fetchone()
        result["INIT_QUEUE_PRESENT"] = bool(row)
        if row:
            for state in ("PENDING", "RUNNING", "DONE", "REVIEW", "UNCERTAIN"):
                result["INIT_QUEUE_"+state] = row[0] == state
            result["INIT_QUEUE_ATTEMPTS"] = int(row[1])
    if conn.execute("SELECT to_regclass(%s)", ("public.serviceit_vps_native_receipts",)).fetchone()[0]:
        for namespace, label in (("AI_NINE_V1", "INIT_NATIVE"), ("B2B_RESEARCH_V4", "RESEARCH_V4")):
            row = conn.execute(
                """SELECT status, field_names IS NOT NULL AND digest_salt IS NOT NULL
                          AND expected_digest IS NOT NULL
                   FROM serviceit_vps_native_receipts WHERE card_id=%s AND namespace=%s""",
                (card, namespace),
            ).fetchone()
            result[label+"_PRESENT"] = bool(row)
            if row:
                for state in ("HOLD", "HOLD_9_WRITTEN", "HOLD_9_PRESENT", "VERIFIED",
                              "NEEDS_REVIEW", "RESERVED", "WRITE_INTENT", "UNCERTAIN",
                              "LEASE_LOST", "IDLE"):
                    result[label+"_"+state] = row[0] == state
                result[label+"_CHECKPOINT_PRESENT"] = bool(row[1])
    return result


def native_checkpoint_details(rows, item, report_key, compute):
    """Fixed enums and digest equality only; never disclose receipt or CRM values."""
    namespaces = frozenset((
        "AI_NINE_V1", "OWN_STOP_V1", "CRM_DUP_V1", "KANBAN_TITLE_V1",
        "TASK_V1", "FNS_CRM_V1", "PROVISIONAL_SCORE_V1", "FREE_MSP_SCORE_V1",
        "B2B_RESEARCH_V1", "B2B_RESEARCH_V2", "B2B_RESEARCH_V3", "B2B_RESEARCH_V4",
        "B2B_PUBLIC_INN_V1", "B2B_PUBLIC_INN_V2",
    ))
    states = ("RESERVED", "WRITE_INTENT", "UNCERTAIN", "LEASE_LOST",
              "HOLD", "HOLD_9_WRITTEN", "HOLD_9_PRESENT", "IDLE",
              "NEEDS_REVIEW", "VERIFIED")
    unresolved = frozenset(states[:4])
    result = {"NATIVE_UNRESOLVED_COUNT": 0, "NATIVE_UNKNOWN_COUNT": 0}
    for namespace, status, names, salt, digest in rows:
        if status in unresolved:
            result["NATIVE_UNRESOLVED_COUNT"] += 1
        if namespace not in namespaces or status not in states:
            result["NATIVE_UNKNOWN_COUNT"] += 1
            continue
        label = "NATIVE_" + namespace + "_"
        result[label + status] = True
        checkpoint = (isinstance(names, list) and len(names) in (1, 2, 3, 9, 12)
                      and all(isinstance(k, str) for k in names)
                      and len(set(names)) == len(names)
                      and salt is not None and digest is not None)
        result[label + "CHECKPOINT"] = checkpoint
        result[label + "REPORT_COVERED"] = checkpoint and report_key in names
        result[label + "CURRENT_DIGEST_MATCH"] = (
            checkpoint and all(k in item for k in names)
            and proof({k: item[k] for k in names}, salt, digest, compute) == "YES")
    return result


def bootstrap_pg_preflight(conn, card, source):
    """Exact candidate's no-write gate, in caller's read-only transaction."""
    row = conn.execute("""
        SELECT EXISTS (
            SELECT 1 FROM serviceit_vps_b2b_inbox b
            JOIN serviceit_vps_new_cards q ON q.card_id=b.card_id
            WHERE b.card_id=%s AND b.source_id=%s AND b.state='VERIFIED'
              AND q.status='REVIEW' AND q.attempts=1
              AND q.last_result='EXACT_WORKER_REVIEW'
              AND (SELECT count(*) FROM serviceit_vps_native_receipts n
                   WHERE n.card_id=b.card_id
                     AND n.namespace IN ('AI_NINE_V1','B2B_RESEARCH_V4')
                     AND n.status='HOLD' AND n.field_names IS NULL
                     AND n.digest_salt IS NULL AND n.expected_digest IS NULL)=2
              AND NOT EXISTS (
                  SELECT 1 FROM serviceit_vps_native_receipts n
                  WHERE n.card_id=b.card_id AND n.status IN
                    ('RESERVED','WRITE_INTENT','UNCERTAIN','LEASE_LOST'))
              AND NOT EXISTS (
                  SELECT 1 FROM serviceit_vps_b2b_dossier_v11_receipts v
                  WHERE v.card_id=b.card_id)
        )
    """, (card, source)).fetchone()
    return bool(row and row[0] is True)


def bootstrap_pg_details(conn, card, source):
    """Break down the unchanged aggregate gate; expose only fixed booleans."""
    row = conn.execute("""
        SELECT
            EXISTS (SELECT 1 FROM serviceit_vps_b2b_inbox
                    WHERE card_id=%s AND source_id=%s AND state='VERIFIED'),
            EXISTS (SELECT 1 FROM serviceit_vps_new_cards
                    WHERE card_id=%s AND status='REVIEW' AND attempts=1
                      AND last_result='EXACT_WORKER_REVIEW'),
            EXISTS (SELECT 1 FROM serviceit_vps_native_receipts
                    WHERE card_id=%s AND namespace='AI_NINE_V1'
                      AND status='HOLD' AND field_names IS NULL
                      AND digest_salt IS NULL AND expected_digest IS NULL),
            EXISTS (SELECT 1 FROM serviceit_vps_native_receipts
                    WHERE card_id=%s AND namespace='B2B_RESEARCH_V4'
                      AND status='HOLD' AND field_names IS NULL
                      AND digest_salt IS NULL AND expected_digest IS NULL),
            NOT EXISTS (SELECT 1 FROM serviceit_vps_native_receipts
                        WHERE card_id=%s AND status IN
                        ('RESERVED','WRITE_INTENT','UNCERTAIN','LEASE_LOST')),
            NOT EXISTS (SELECT 1 FROM serviceit_vps_b2b_dossier_v11_receipts
                        WHERE card_id=%s)
    """, (card, source, card, card, card, card, card)).fetchone()
    keys = ("PG_IDENTITY", "PG_QUEUE_REASON", "PG_INIT_NULL_CHECKPOINT",
            "PG_V4_NULL_CHECKPOINT", "PG_NO_UNCERTAIN_NATIVE", "PG_NO_V11")
    return {"BOOTSTRAP_"+key: bool(row and len(row) == len(keys) and row[i] is True)
            for i, key in enumerate(keys)}


def bootstrap_value_details(item, fields, prefix, source_expected):
    """Fixed semantic slots and source-template equality; never expose values."""
    names = ("AI_STATUS", "AI_SUMMARY", "AI_QUOTE", "AI_HYPOTHESIS",
             "AI_LIMITATIONS", "AI_RECOMMENDATION", "AI_NEXT_ACTION",
             "AI_MANAGER_BRIEF", "AI_FULL_REPORT")
    existing = {k: item[k] for k in fields if k in item and item[k] not in (None, "")}
    result = {"BOOTSTRAP_VALUE_"+name: prefix+name in existing for name in names}
    result["BOOTSTRAP_SOURCE_TEMPLATE_EVALUATED"] = False
    result["BOOTSTRAP_SOURCE_TEMPLATE_EQUAL"] = False
    try:
        expected = source_expected()
        if type(expected) is dict and set(expected) == set(fields):
            result["BOOTSTRAP_SOURCE_TEMPLATE_EVALUATED"] = True
            result["BOOTSTRAP_SOURCE_TEMPLATE_EQUAL"] = (
                len(existing) == 1 and all(type(v) is str and bool(v.strip())
                and expected[k] == v for k, v in existing.items()))
    except Exception:
        pass
    return result


def bootstrap_crm_preflight(item, fields, all_fields, status_key, preliminary):
    """Fixed booleans only; equality is compatibility, not authorship proof."""
    readable = all(k in item for k in all_fields)
    commercial_empty = all(k in item and item[k] in (None, "")
                           for k in all_fields - fields)
    missing_status = status_key in item and item[status_key] in (None, "")
    existing = {k: item[k] for k in fields if k in item and item[k] not in (None, "")}
    minimal = len(existing) <= 1
    compatible = False
    if readable and minimal and missing_status:
        try:
            expected = preliminary(item)
            compatible = all(type(v) is str and bool(v.strip()) and expected.get(k) == v
                             for k, v in existing.items())
        except Exception:
            compatible = False
    return {
        "BOOTSTRAP_FIELDS_READABLE": readable,
        "BOOTSTRAP_COMMERCIAL_EMPTY": commercial_empty,
        "BOOTSTRAP_STATUS_EMPTY": missing_status,
        "BOOTSTRAP_MINIMAL": minimal,
        "BOOTSTRAP_PRELIMINARY_EQUAL": compatible,
    }


def sparse_preflight(item, notice, card, source, safe_notice, status_key, fields, report_key, limit_text, limit_report):
    """Evaluate proposed sparse snapshot and signed source without calls or writes."""
    values = {key: item.get(key) for key in fields}
    status = values.get(status_key)
    status_present = type(status) is str and bool(status.strip())
    valid = len(values) == 9 and status_present and all(
        v is None or (type(v) is str and len(v) <= (limit_report if k == report_key else limit_text))
        for k, v in values.items()
    )
    try:
        url, title = safe_notice(notice, card, source, item)
        source_ok = bool(title and url == notice["source_url"])
    except Exception:
        source_ok = False
    return status_present, valid, source_ok


def intake_queue_preflight(conn):
    """Report only B2B intake counts; not an authorization or a stable lock."""
    if conn.execute("SHOW transaction_read_only").fetchone()[0] != "on":
        raise RuntimeError("INTAKE_PREFLIGHT_NOT_READ_ONLY")
    pending, uncertain = conn.execute("""
        SELECT count(*) FILTER (WHERE state='PENDING'),
               count(*) FILTER (WHERE state='POST_UNCERTAIN')
        FROM serviceit_vps_b2b_inbox
    """).fetchone()
    emit("INTAKE_PENDING_COUNT", pending)
    emit("INTAKE_POST_UNCERTAIN_COUNT", uncertain)
    emit("INTAKE_QUEUE_QUIESCENT_SAMPLE", "YES" if pending == 0 and uncertain == 0 else "NO")


def main():
    emit("COORDINATOR_START", "YES")
    exact = len(sys.argv) == 2 and exact_file("serviceit_vps_b2b_dossier_v11_worker.py", sys.argv[1])
    emit("LIVE_SHA_MATCH", "YES" if exact else "NO")
    if not exact:
        return 2
    import httpx
    from leadpilot.serviceit_vps_pg_queue import db, secret_file
    from leadpilot.serviceit_vps_b2b_dossier_v11_worker import compute_digest, eligible_one
    from leadpilot.serviceit_b2b_dossier_v11 import STATUS, REPORT, LIMIT_TEXT, LIMIT_REPORT
    from leadpilot.serviceit_vps_native_fence import digested
    from leadpilot.serviceit_vps_b2b_deep_research import safe_notice
    from leadpilot.serviceit_enrichment_worker import Rest, normalized, validate_identity, FIELDS
    from leadpilot.serviceit_windows_autofill import preliminary_fields
    from leadpilot.serviceit_b2b_hold_ai_fields import AI_FIELDS, PREFIX, hold_analysis_fields
    from leadpilot.b2b_email_opportunity_bridge import classify_services
    emit("COORDINATOR_IMPORTS", "YES")
    env = dict(os.environ)
    with db(env) as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        intake_queue_preflight(conn)
        rows = conn.execute("""
            SELECT v.card_id,v.status,v.source_hash,v.after_fields,v.salt,v.digest,b.source_id,v.before_fields
            FROM serviceit_vps_b2b_dossier_v11_receipts v
            LEFT JOIN serviceit_vps_b2b_inbox b ON b.card_id=v.card_id AND b.state='VERIFIED'
            WHERE v.status IN ('CONFLICT','UNCERTAIN','WRITE_INTENT')
               OR (v.status='RESERVED' AND v.updated_at < now()-interval '30 minutes')
            ORDER BY v.card_id LIMIT 31
        """).fetchall()
        emit("BLOCKER_SCAN_COMPLETE", "YES" if len(rows) <= 30 else "NO")
        emit("BLOCKER_ROWS_SEEN", len(rows))
        for i, (card, status, saved, fields, salt, digest, source, before) in enumerate(rows[:30], 1):
            emit(f"BLOCKER_{i}_CARD", card)
            emit(f"BLOCKER_{i}_STATUS", status)
            emit(f"BLOCKER_{i}_SOURCE_MATCH", "YES" if source_matches(source, saved) else "NO")
            emit(f"BLOCKER_{i}_STORED_PROOF", proof(fields, salt, digest, compute_digest))
        data = {}
        revisions = {}
        notices = {}
        native_checkpoints = []
        candidate = eligible_one(conn)
        emit("V11_NEXT_ELIGIBLE_CARD", int(candidate[0]) if candidate else 0)
        for tender in TARGETS:
            source = f"B2B-CENTER-{tender}"
            row = conn.execute("""
                SELECT b.state,b.card_id,v.status,v.source_hash,v.after_fields,v.salt,v.digest,
                       EXISTS (SELECT 1 FROM serviceit_vps_b2b_dossier_v12_continuity_receipts a
                               WHERE a.card_id=b.card_id),
                       b.geo_attempts, b.write_started_at IS NOT NULL
                FROM serviceit_vps_b2b_inbox b
                LEFT JOIN serviceit_vps_b2b_dossier_v11_receipts v ON v.card_id=b.card_id
                WHERE b.source_id=%s
            """, (source,)).fetchone()
            data[tender] = row
            if row and row[1] is not None:
                revisions[tender] = {}
                # Static table names only; SELECT in the existing read-only transaction.
                for label, table in (
                    ("V19", "serviceit_vps_b2b_v19_research_receipts"),
                    ("V20", "serviceit_vps_b2b_v20_revision_receipts"),
                ):
                    if conn.execute("SELECT to_regclass(%s)", ("public."+table,)).fetchone()[0]:
                        latest = conn.execute(
                            f"SELECT source_hash,after_fields,salt,digest FROM {table} "
                            "WHERE card_id=%s AND status='VERIFIED' "
                            "ORDER BY updated_at DESC LIMIT 1", (row[1],)
                        ).fetchone()
                        if latest:
                            revisions[tender][label] = latest
                if conn.execute("SELECT to_regclass(%s)", (
                    "public.serviceit_vps_b2b_dossier_consistency_v37_receipts",
                )).fetchone()[0]:
                    latest = conn.execute("""
                        SELECT source_hash,after_fields,salt,digest
                        FROM serviceit_vps_b2b_dossier_consistency_v37_receipts
                        WHERE card_id=%s AND status='VERIFIED'
                        ORDER BY attempt_no DESC LIMIT 1
                    """, (row[1],)).fetchone()
                    if latest:
                        revisions[tender]["V37"] = latest
            emit(f"TENDER_{tender}_PG", row[0] if row else "ABSENT")
            if row:
                emit(f"TENDER_{tender}_GEO_ATTEMPTS", int(row[8]))
                emit(f"TENDER_{tender}_WRITE_STARTED", "YES" if row[9] else "NO")
            if row and row[1] is not None:
                emit(f"TENDER_{tender}_PG_CARD", row[1])
                emit(f"TENDER_{tender}_V11", row[2] or "NONE")
                emit(f"TENDER_{tender}_V11_PROOF", proof(row[4], row[5], row[6], compute_digest))
                emit(f"TENDER_{tender}_V11_SOURCE_MATCH", "YES" if source_matches(source, row[3]) else "NO")
                emit(f"TENDER_{tender}_V12_PRESENT", "YES" if row[7] else "NO")
                if row[0] == "VERIFIED" and row[2] is None:
                    notices[tender] = conn.execute(
                        "SELECT notice_json FROM serviceit_vps_b2b_inbox "
                        "WHERE source_id=%s AND card_id=%s AND state='VERIFIED'",
                        (source, row[1]),
                    ).fetchone()[0]
                    for key, value in native_init_trace(conn, row[1]).items():
                        emit(f"TENDER_{tender}_"+key,
                             ("YES" if value else "NO") if type(value) is bool else value)
                    if tender == 4700472 and row[1] == 259:
                        emit(f"TENDER_{tender}_BOOTSTRAP_PG_GATE", "YES" if
                             bootstrap_pg_preflight(conn, row[1], source) else "NO")
                        native_checkpoints = conn.execute(
                            "SELECT namespace,status,field_names,digest_salt,expected_digest "
                            "FROM serviceit_vps_native_receipts WHERE card_id=%s ORDER BY namespace",
                            (row[1],),
                        ).fetchall()
                        for key, value in bootstrap_pg_details(conn, row[1], source).items():
                            emit(f"TENDER_{tender}_"+key, "YES" if value else "NO")
                    v10, research = v11_prerequisites(conn, row[1])
                    emit(f"TENDER_{tender}_V10_GATE", v10)
                    emit(f"TENDER_{tender}_RESEARCH_V4_GATE", research)
                    emit(f"TENDER_{tender}_V11_PREDECESSOR_GATE",
                         "YES" if "YES" in (v10, research) else
                         "NONE" if "NONE" in (v10, research) else "NO")
    emit("PG_READ_COMPLETE", "YES")
    secret = secret_file(env, "SERVICEIT_BITRIX_WEBHOOK")
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=12) as client:
        rest = Rest(secret, client)
        complete = True
        def read_card(card):
            item = normalized(rest("crm.item.get", {
                "entityTypeId": 1062, "id": card, "useOriginalUfNames": "Y"
            })["item"])
            validate_identity(item, card)
            return item
        for i, (card, status, saved, fields, salt, digest, source, before) in enumerate(rows[:30], 1):
            if not source_matches(source, saved):
                continue
            try:
                item = read_card(card)
                same = item.get(PREFIX+"SIGNAL_ID") == source
                emit(f"BLOCKER_{i}_CRM_IDENTITY", "YES" if same else "NO")
                if same:
                    current = {key: item.get(key) for key in AI_FIELDS}
                    emit(f"BLOCKER_{i}_CRM_PROOF", proof(current, salt, digest, compute_digest))
                    emit(f"BLOCKER_{i}_BEFORE_FIELDS_EQUAL", "YES" if current == before else "NO")
            except Exception:
                complete = False
                emit(f"BLOCKER_{i}_CRM_READ_COMPLETE", "NO")
        for tender, row in data.items():
            label = f"TENDER_{tender}_"
            source = f"B2B-CENTER-{tender}"
            try:
                if not row or row[1] is None:
                    continue
                card = int(row[1])
                emit(label+"CRM_READ_CARD", card)
                item = read_card(card)
                same = item.get(PREFIX+"SIGNAL_ID") == source and bool(row and row[1] == card)
                emit(label+"CRM_IDENTITY", "YES" if same else "NO")
                current = {key: item.get(key) for key in AI_FIELDS}
                emit(label+"AI_FIELDS_NONEMPTY", sum(isinstance(v, str) and bool(v.strip()) for v in current.values()))
                emit(label+"AI_FIELDS_TOTAL", len(AI_FIELDS))
                if same and tender in notices:
                    status_ok, sparse_ok, source_ok = sparse_preflight(
                        item, notices[tender], card, source, safe_notice,
                        STATUS, AI_FIELDS, REPORT, LIMIT_TEXT, LIMIT_REPORT)
                    emit(label+"AI_STATUS_PRESENT", "YES" if status_ok else "NO")
                    emit(label+"SPARSE_SNAPSHOT_VALID", "YES" if sparse_ok else "NO")
                    emit(label+"SIGNED_NOTICE_CARD_MATCH", "YES" if source_ok else "NO")
                    if tender == 4700472 and card == 259 and source_ok:
                        for key, value in native_checkpoint_details(
                            native_checkpoints, item, REPORT, digested
                        ).items():
                            emit(label+key, ("YES" if value else "NO") if type(value) is bool else value)
                        for key, value in bootstrap_crm_preflight(
                            item, AI_FIELDS, FIELDS, STATUS, preliminary_fields
                        ).items():
                            emit(label+key, "YES" if value else "NO")
                        for key, value in bootstrap_value_details(
                            item, AI_FIELDS, PREFIX, lambda: hold_analysis_fields(
                                notices[tender], classify_services(notices[tender]["subject"]))
                        ).items():
                            emit(label+key, "YES" if value else "NO")
                if row and row[2] == "VERIFIED" and same:
                    emit(label+"V11_CURRENT_FIELDS_EQUAL", "YES" if current == row[4] else "NO")
                    # Later legitimate revisions may supersede raw V11 fields.
                    emit(label+"V11_CURRENT_PROOF", proof(current, row[5], row[6], compute_digest))
                    for version in ("V19", "V20"):
                        revision = revisions.get(tender, {}).get(version)
                        emit(label+version+"_VERIFIED_PRESENT", "YES" if revision else "NO")
                        if revision:
                            emit(label+version+"_CURRENT_PROOF", "YES" if revision_proof(
                                current, source, revision, compute_digest) else "NO")
                    v37 = revisions.get(tender, {}).get("V37")
                    emit(label+"V37_VERIFIED_PRESENT", "YES" if v37 else "NO")
                    if v37:
                        emit(label+"V37_SOURCE_MATCH", "YES" if source_matches(source, v37[0]) else "NO")
                        emit(label+"V37_STORED_PROOF", proof(v37[1], v37[2], v37[3], v37_patch_digest))
                        emit(label+"V37_CURRENT_PATCH_PROOF", "YES" if v37_patch_proof(
                            item, source, v37, PREFIX+"REVIEW_DECISION") else "NO")
                        if isinstance(v37[1], dict):
                            emit(label+"V37_AI_FIELDS_COVERED", len(set(v37[1]) & set(AI_FIELDS)))
            except Exception:
                complete = False
                emit(label+"CRM_READ_COMPLETE", "NO")
        emit("CRM_READ_COMPLETE", "YES" if complete else "NO")
    emit("CRM_WRITES", 0)
    emit("PG_WRITES", 0)
    return 0 if complete and len(rows) <= 30 else 2


if __name__ == "__main__":
    try:
        raise SystemExit(writer() if "--writer" in sys.argv else main())
    except Exception as exc:
        # Fixed categorical codes only. No exception text, SQL, tokens or data.
        code = 1 if isinstance(exc, ImportError) else 2 if isinstance(exc, OSError) else 3 if isinstance(exc, ValueError) else 4
        emit("AUDIT_ERROR_CLASS", code)
        emit("AUDIT_COMPLETE", "NO")
        raise SystemExit(2) from None
