"""Host-side adapter candidate for the existing guarded B2B release.

No CLI, no import-time IO, no workflow trigger. The existing guarded release
must supply fresh independent attestation, exact-head CI and tender-active
proof before calling run_recovery. The adapter does not replace the writer,
change configuration, perform CRM mutations or retry an uncertain operation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

SOURCE = "B2B-CENTER-4699964"
VERSION = "b2b-4699964-row-v1"
WRITER = "serviceit-b2b-vps-writer-1"
LIMIT = 1024 * 1024


class ReleaseBlocked(RuntimeError):
    pass


def require(ok, code):
    if not ok:
        raise ReleaseBlocked(code)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _pin(value, pattern, code):
    require(isinstance(value, str) and re.fullmatch(pattern, value) is not None, code)


def _docker(argv, *, data=None, timeout=60):
    # Never stream subprocess output or exception details to CI. Capture may
    # contain the private snapshot; only the host stage receives those bytes.
    try:
        result = subprocess.run(["docker", *argv], input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseBlocked("DOCKER_RESULT_UNCONFIRMED") from None
    require(result.returncode == 0, "DOCKER_RESULT_UNCONFIRMED")
    require(len(result.stdout) <= LIMIT, "DOCKER_OUTPUT_TOO_LARGE")
    return result.stdout


def _attest(container, image, geo_sha, bridge_sha):
    try:
        items = json.loads(_docker(["inspect", WRITER]))
        item = items[0]
    except (ValueError, IndexError, KeyError, TypeError):
        raise ReleaseBlocked("WRITER_INSPECT_INVALID") from None
    require(len(items) == 1 and item.get("Id") == container
            and item.get("Image") == image and item.get("State", {}).get("Running") is True,
            "WRITER_IDENTITY_DRIFT")
    for module, expected in (("serviceit_b2b_moscow_geo.py", geo_sha),
                             ("serviceit_vps_b2b_bridge.py", bridge_sha)):
        raw = _docker(["exec", container, "sha256sum", "/app/leadpilot/" + module])
        require(raw.split()[:1] == [expected.encode("ascii")], "WRITER_SOURCE_DRIFT")


def _module_source(stage, filename, expected):
    path = stage / filename
    require(path.is_file() and not path.is_symlink(), "CANDIDATE_FILE_INVALID")
    raw = path.read_bytes()
    require(len(raw) <= LIMIT and digest(raw) == expected, "CANDIDATE_SOURCE_DRIFT")
    source = raw.decode("utf-8")
    compile(source, filename, "exec")
    return source


def _private_directory(stage):
    fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise ReleaseBlocked("RELEASE_STAGE_NOT_PRIVATE")
    return fd


def _durable_file(directory, name, raw):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(directory)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        result = stream.read(LIMIT + 1)
    require(result == raw, "RELEASE_STAGE_READBACK_DRIFT")
    return result


def _snapshot_identity(raw, fingerprint, release_sha, run_id):
    require(0 < len(raw) <= LIMIT, "SNAPSHOT_SIZE_INVALID")
    try:
        data = json.loads(raw)
        row = data["row"]
        require(data["version"] == VERSION and data["release_sha"] == release_sha
                and data["run_id"] == run_id and data["fingerprint"] == fingerprint
                and row["source_id"] == SOURCE and row["state"] == "REVIEW"
                and row["geo_attempts"] == 3 and row["write_started_at"] is None
                and row["card_id"] is None and row["geo_retry_at"] is None,
                "SNAPSHOT_IDENTITY_DRIFT")
    except (ValueError, KeyError, TypeError):
        raise ReleaseBlocked("SNAPSHOT_INVALID") from None


def _probe(recovery, snapshot, fingerprint, release_sha, run_id, *, mode, sha=None):
    # The code, not secret values or snapshot bytes, is passed as an argument.
    # Load exact candidate files in memory in the existing read-only container.
    return ("import os, sys, types, httpx\n"
            "from leadpilot.serviceit_vps_pg_queue import db, secret_file\n"
            "from leadpilot.bitrix_metadata_audit import validate_webhook\n"
            "import hashlib\n"
            "pkg=types.ModuleType('ops'); pkg.__path__=[]; sys.modules['ops']=pkg\n"
            "def load(name, code):\n"
            "    mod=types.ModuleType('ops.'+name); sys.modules[mod.__name__]=mod\n"
            "    setattr(pkg,name,mod); exec(compile(code,name+'.py','exec'),mod.__dict__)\n"
            "    return mod\n"
            "rec=load('serviceit_b2b_geo_review_recovery',"+repr(recovery)+")\n"
            "snap=load('serviceit_b2b_geo_review_snapshot',"+repr(snapshot)+")\n"
            "args="+repr(dict(expected_snapshot=fingerprint,release_sha=release_sha,run_id=run_id))+"\n"
            "mode="+repr(mode)+"\nexpected_digest="+repr(sha)+"\n"
            + """
try:
    env=dict(os.environ)
    webhook=secret_file(env,"SERVICEIT_BITRIX_WEBHOOK")
    base=validate_webhook(webhook).rstrip("/")
    allowed={base+"/crm.item.get.json",base+"/crm.item.list.json"}
    def read_only_request(request):
        if request.method=="POST":
            if str(request.url) not in allowed:
                raise RuntimeError("NON_READONLY_POST_BLOCKED")
        elif request.method not in ("GET","HEAD"):
            raise RuntimeError("NON_READONLY_HTTP_BLOCKED")
    with db(env) as con:
        with httpx.Client(trust_env=False,follow_redirects=False,timeout=15,
                          event_hooks={"request":[read_only_request]}) as client:
            if mode=="capture":
                con.execute("SET default_transaction_read_only = on")
                rec.require(con.execute("SHOW default_transaction_read_only").fetchone()==("on",),
                            "SESSION_NOT_READONLY")
                rec.require(rec.preflight(con,client,webhook,env)==args["expected_snapshot"],
                            "FRESH_PREFLIGHT_DRIFT")
                raw=snap.capture_snapshot(con,**args)
                sys.stdout.buffer.write(raw)
            elif mode=="apply":
                raw=sys.stdin.buffer.read(1048577)
                rec.require(0<len(raw)<=1048576,"SNAPSHOT_SIZE_INVALID")
                snap.validate_snapshot(raw,expected_digest=expected_digest,**args)
                # Compare the complete eligible row again, not just its fingerprint.
                fresh=snap.capture_snapshot(con,**args)
                rec.require(fresh==raw,"FULL_SNAPSHOT_DRIFT")
                rec.require(rec.apply_recovery(con,client,webhook,env,
                            expected_snapshot=args["expected_snapshot"])==rec.SOURCE,
                            "RECOVERY_SOURCE_MISMATCH")
                print("RECOVERY_APPLIED=YES")
            else:
                raise RuntimeError("MODE_INVALID")
except Exception:
    raise SystemExit(2) from None
""")


def run_recovery(stage, *, container, image, geo_sha, bridge_sha, recovery_sha,
                 snapshot_sha, expected_snapshot, release_sha, run_id):
    """Call only from an already-authorized guarded release, not standalone.

    The caller must enforce exact-head CI and current public active proof,
    pin all inputs and hold the existing release concurrency lock.
    This function never retries and never performs automatic rollback.
    A durable apply.started marker is written before the sole write attempt.
    """
    for value, pattern, code in (
        (container, r"[a-f0-9]{64}", "CONTAINER_PIN_INVALID"),
        (image, r"sha256:[a-f0-9]{64}", "IMAGE_PIN_INVALID"),
        (release_sha, r"[a-f0-9]{40}", "RELEASE_PIN_INVALID"),
        (run_id, r"[0-9]{7,16}", "RUN_PIN_INVALID"),
        *((v, r"[a-f0-9]{64}", "HASH_PIN_INVALID") for v in
          (geo_sha, bridge_sha, recovery_sha, snapshot_sha, expected_snapshot)),
    ):
        _pin(value, pattern, code)
    stage = Path(stage)
    directory = _private_directory(stage)
    try:
        recovery = _module_source(stage, "serviceit_b2b_geo_review_recovery.py", recovery_sha)
        snapshot = _module_source(stage, "serviceit_b2b_geo_review_snapshot.py", snapshot_sha)
        _attest(container, image, geo_sha, bridge_sha)
        capture = _probe(recovery, snapshot, expected_snapshot, release_sha, run_id, mode="capture")
        raw = _docker(["exec", container, "python", "-B", "-c", capture], timeout=120)
        _snapshot_identity(raw, expected_snapshot, release_sha, run_id)
        saved = _durable_file(directory, "recovery-"+run_id+"-"+VERSION+".json", raw)
        sha = digest(saved)
        _attest(container, image, geo_sha, bridge_sha)
        apply = _probe(recovery, snapshot, expected_snapshot, release_sha, run_id,
                       mode="apply", sha=sha)
        marker = json.dumps({"run_id":run_id,"release_sha":release_sha,"snapshot_sha256":sha},
                            sort_keys=True).encode("ascii")
        _durable_file(directory, "apply.started", marker)
        result = _docker(["exec", "-i", container, "python", "-B", "-c", apply],
                         data=saved, timeout=120)
        require(result.strip() == b"RECOVERY_APPLIED=YES", "RECOVERY_RESULT_UNCONFIRMED")
        _durable_file(directory, "apply.confirmed", marker)
        return sha
    finally:
        os.close(directory)
