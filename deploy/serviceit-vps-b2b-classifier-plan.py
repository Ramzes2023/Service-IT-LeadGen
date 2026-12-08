#!/usr/bin/env python3
"""Offline plan assembler for the classifier-only guarded cutover.

This is not a release authorization. The caller must independently verify the
audit workflow/run/attempt/job, trusted main and candidate refs, exact-head CI,
and exclusion of concurrent writers/releases before invoking this tool.
Input is an allow-listed status file from that verified read-only audit.
No network, Docker, credentials, or production writes are used here.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import time

ROLES = {
    "RECEIVER": "serviceit-b2b-vps-receiver-1",
    "WRITER": "serviceit-b2b-vps-writer-1",
    "COORDINATOR": "serviceit-leadgen-vps-coordinator-1",
}
HEX = r"[a-f0-9]{64}"
REQUIRED = {
    "B2B_EXACT_INTAKE_PENDING_COUNT": "0",
    "B2B_EXACT_INTAKE_POST_UNCERTAIN_COUNT": "0",
    "B2B_EXACT_INTAKE_QUEUE_QUIESCENT_SAMPLE": "YES",
}
for role in ROLES:
    for suffix, pattern in {
        "CONTAINER": HEX, "IMAGE": "sha256:" + HEX,
        "SOURCE": HEX, "IMAGE_SOURCE": HEX,
        "MATCH_MAIN": "YES", "IMAGE_MATCH_RUNNING": "YES",
    }.items():
        REQUIRED[f"B2B_CLASSIFIER_{role}_{suffix}"] = pattern


def parse_status(status):
    values = {}
    for line in status.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in REQUIRED or key in values:
            raise ValueError("unexpected or repeated audit record")
        if not re.fullmatch(REQUIRED[key], value):
            raise ValueError("audit gate not satisfied")
        values[key] = value
    if set(values) != set(REQUIRED):
        raise ValueError("incomplete audit")
    return values


def build_plan(status, run_id, head_sha, audit_epoch, old_bytes,
               new_bytes, backup_bytes, *, now=None):
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]{7,16}", run_id):
        raise ValueError("invalid run ID")
    if not isinstance(head_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", head_sha):
        raise ValueError("invalid head SHA")
    now = time.time() if now is None else now
    if type(audit_epoch) is not int or not 0 <= now - audit_epoch <= 900:
        raise ValueError("stale or future audit")
    if not (0 < len(old_bytes) <= 190000 and 0 < len(new_bytes) <= 190000
            and 0 < len(backup_bytes) <= 100000):
        raise ValueError("invalid source size")
    values = parse_status(status)
    old_sha, new_sha, backup_sha = (
        hashlib.sha256(data).hexdigest()
        for data in (old_bytes, new_bytes, backup_bytes))
    if old_sha == new_sha:
        raise ValueError("classifier unchanged")
    identities = {}
    for role, name in ROLES.items():
        prefix = f"B2B_CLASSIFIER_{role}_"
        if values[prefix + "SOURCE"] != old_sha or values[prefix + "IMAGE_SOURCE"] != old_sha:
            raise ValueError("original classifier source mismatch")
        identities[name] = {
            "container": values[prefix + "CONTAINER"],
            "image": values[prefix + "IMAGE"],
        }
    if len({v["container"] for v in identities.values()}) != len(ROLES):
        raise ValueError("duplicate container identity")
    coordinator = identities.pop(ROLES["COORDINATOR"])
    return {
        "schema": 1, "run_id": run_id, "head_sha": head_sha,
        "audit_epoch": audit_epoch, "old_sha": old_sha, "new_sha": new_sha,
        "backup_sha": backup_sha, "coordinator": coordinator,
        "services": identities,
    }


def bounded_read(path, limit):
    with Path(path).open("rb") as handle:
        data = handle.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("invalid input size")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("status", "run-id", "head-sha", "old-source", "new-source",
                 "backup-source", "output"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--audit-epoch", type=int, required=True)
    args = parser.parse_args()
    plan = build_plan(
        bounded_read(args.status, 12000).decode("ascii"),
        args.run_id, args.head_sha, args.audit_epoch,
        bounded_read(args.old_source, 190000),
        bounded_read(args.new_source, 190000),
        bounded_read(args.backup_source, 100000))
    data = (json.dumps(plan, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    print(hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
