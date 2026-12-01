"""Host invocation gate for the existing ServiceIT B2B guarded release.

Candidate only. The existing guarded workflow must independently verify exact-head
CI, current main/PR identities, authentic successful fresh production preflight
and current public tender status before invoking this entrypoint. No automatic
deployment, CRM HTTP writes, config changes or retries are implemented here.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import types

CANDIDATE = "38e776b057557b7ca3d6a435ca7a90ebaec68143"
BLOBS = {
    "serviceit_b2b_geo_review_release.py": "597d9222daf065a021347fb23a09589b7ff5c353",
    "serviceit_b2b_geo_review_recovery.py": "9690d3abda601e1f69601fe66e89e9423d29e4fc",
    "serviceit_b2b_geo_review_snapshot.py": "d2ed80b7397864e046e483f7cb2d004c9e6108cc",
}
AUTHORIZE = "SERVICEIT_B2B_RECOVER_4699964"
# 2026-12-02 17:00 Moscow / 14:00 UTC. Never extend from operator input.
DEADLINE = 1796220000
MAX_AGE = 900
MIN_REMAINING = 300
LIMIT = 1024 * 1024
FENCE = ".serviceit-b2b-4699964-recovery-v1.started"


class Blocked(RuntimeError):
    pass


def require(condition, code):
    if not condition:
        raise Blocked(code)


def _pin(value, pattern):
    require(isinstance(value, str) and re.fullmatch(pattern, value) is not None,
            "PIN_INVALID")


def _fresh(now, preflight_at, active_at):
    require(type(preflight_at) is int and type(active_at) is int,
            "TIMESTAMP_INVALID")
    require(0 <= now - preflight_at <= MAX_AGE
            and 0 <= now - active_at <= MAX_AGE, "EVIDENCE_STALE")
    require(now + MIN_REMAINING < DEADLINE, "TENDER_DEADLINE_GUARD")


def _load(stage):
    verified = {}
    for name, blob in BLOBS.items():
        fd = os.open(stage / name, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid(),
                    "CANDIDATE_FILE_INVALID")
            raw = stream.read(LIMIT + 1)
        require(0 < len(raw) <= LIMIT, "CANDIDATE_SIZE_INVALID")
        git_raw = ("blob %d\0" % len(raw)).encode("ascii") + raw
        require(hashlib.sha1(git_raw, usedforsecurity=False).hexdigest() == blob,
                "CANDIDATE_BLOB_DRIFT")
        verified[name] = raw
    name = "serviceit_b2b_geo_review_release.py"
    adapter = types.ModuleType("pinned_b2b_release_adapter")
    exec(compile(verified[name], name, "exec"), adapter.__dict__)
    return adapter, {
        "recovery_sha": hashlib.sha256(
            verified["serviceit_b2b_geo_review_recovery.py"]).hexdigest(),
        "snapshot_sha": hashlib.sha256(
            verified["serviceit_b2b_geo_review_snapshot.py"]).hexdigest(),
    }


def _fence(config, run_id, preflight_id):
    # This marker is global across workflow run IDs. Even a failed or ambiguous
    # adapter result must not silently authorize another attempt.
    directory = os.open(config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(FENCE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
        except FileExistsError:
            raise Blocked("PRIOR_RECOVERY_ATTEMPT_REQUIRES_AUDIT") from None
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps({"candidate": CANDIDATE, "run_id": run_id,
                                     "preflight_id": preflight_id},
                                    sort_keys=True).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


def run(home, *, authorization, candidate, run_id, preflight_id, preflight_at,
        active_at, container, image, geo_sha, bridge_sha, fingerprint, clock=time.time):
    import fcntl
    require(authorization == AUTHORIZE and candidate == CANDIDATE,
            "AUTHORIZATION_OR_CANDIDATE_INVALID")
    for value, pattern in ((run_id, r"[0-9]{7,16}"),
                           (preflight_id, r"[0-9]{7,16}"),
                           (image, r"sha256:[a-f0-9]{64}"),
                           *((v, r"[a-f0-9]{64}") for v in
                             (container, geo_sha, bridge_sha, fingerprint))):
        _pin(value, pattern)
    require(run_id != preflight_id, "PREFLIGHT_RUN_ID_INVALID")
    _fresh(clock(), preflight_at, active_at)
    root = Path(home) / "serviceit"
    config = root / "config"
    stage = root / "staging" / ("b2b-recovery-" + run_id)
    require(not root.is_symlink() and not config.is_symlink()
            and not stage.parent.is_symlink() and not stage.is_symlink(),
            "RELEASE_PATH_INVALID")
    # Same host lock as the existing geo overlay installer; no competing
    # deployment may modify writer identity while the adapter runs.
    fd = os.open(config / ".serviceit-five-minute-activate.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as guard:
        info = os.fstat(guard.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid(),
                "RELEASE_LOCK_INVALID")
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Blocked("RELEASE_LOCK_BUSY") from None
        adapter, hashes = _load(stage)
        _fresh(clock(), preflight_at, active_at)
        # Attest before consuming the one-shot fence; adapter repeats this
        # independently before capture and before apply.
        adapter._attest(container, image, geo_sha, bridge_sha)
        _fresh(clock(), preflight_at, active_at)
        _fence(config, run_id, preflight_id)
        return adapter.run_recovery(
            stage, container=container, image=image, geo_sha=geo_sha,
            bridge_sha=bridge_sha, expected_snapshot=fingerprint,
            release_sha=candidate, run_id=run_id, **hashes)


def main(argv):
    require(len(argv) == 12, "ARGUMENT_COUNT_INVALID")
    (authorization, candidate, run_id, preflight_id, preflight_at, active_at,
     container, image, geo_sha, bridge_sha, fingerprint, controller_sha) = argv
    _pin(controller_sha, r"[a-f0-9]{64}")
    require(hashlib.sha256(Path(__file__).read_bytes()).hexdigest() == controller_sha,
            "CONTROLLER_SOURCE_DRIFT")
    for value in (preflight_at, active_at):
        _pin(value, r"[0-9]{10}")
    result = run(Path.home(), authorization=authorization, candidate=candidate,
                 run_id=run_id, preflight_id=preflight_id,
                 preflight_at=int(preflight_at), active_at=int(active_at),
                 container=container, image=image, geo_sha=geo_sha,
                 bridge_sha=bridge_sha, fingerprint=fingerprint)
    _pin(result, r"[a-f0-9]{64}")
    print("B2BREC_DURABLE_SNAPSHOT_SHA256=" + result.upper())
    print("B2BREC_RECOVERY_APPLIED=YES")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Blocked as exc:
        print("B2BREC_HOST_GUARD=" + str(exc))
        raise SystemExit(2) from None
    except Exception:
        # Never publish exception detail, snapshot bytes, or environment.
        print("B2BREC_HOST_GUARD=RESULT_UNCONFIRMED")
        raise SystemExit(2) from None
