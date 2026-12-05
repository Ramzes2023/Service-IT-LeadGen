#!/usr/bin/env python3
"""Guarded B2B-only production container promotion with preserved rollback containers.

Operates through existing Docker permissions; never reads or logs secret values.
Only receiver/writer are touched. New image must independently pass the live
read-only Bitrix source identity check before old containers are stopped.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.request import urlopen

RECEIVER = "serviceit-b2b-vps-receiver-1"
WRITER = "serviceit-b2b-vps-writer-1"
CORE = "serviceit-leadgen-vps-coordinator-1"
IMAGE = "serviceit-vps-b2b-direct:20261109-pilot"
MOUNTS = {
    RECEIVER: {
        "/run/secrets/serviceit_pg_password",
        "/run/secrets/serviceit_b2b_hmac",
    },
    WRITER: {
        "/run/secrets/serviceit_pg_password",
        "/run/secrets/serviceit_bitrix_webhook",
    },
}
ALLOWED_ENV = {
    "SERVICEIT_PG_HOST", "SERVICEIT_PG_PORT",
    "SERVICEIT_PG_DB", "SERVICEIT_PG_USER", "SERVICEIT_PG_PASSWORD_FILE",
    "SERVICEIT_VPS_B2B_RECEIVER_ENABLED",
    "SERVICEIT_VPS_B2B_GH_WRITERS_DISABLED_ACK",
    "SERVICEIT_VPS_INTAKE_ENABLED", "SERVICEIT_VPS_B2B_HMAC_KEY_FILE",
    "SERVICEIT_BITRIX_WEBHOOK_FILE",
    "SERVICEIT_VPS_B2B_WRITER_ENABLED", "SERVICEIT_VPS_WRITER_MODE",
    "SERVICEIT_VPS_CUTOVER_AUTHORIZED",
    "SERVICEIT_VPS_OLD_GH_WRITERS_DISABLED_ACK",
    "SERVICEIT_VPS_POLL_ENABLED", "SERVICEIT_AI_PROVIDER",
    "SERVICEIT_WORKER_MODEL_PRIVACY_APPROVED",
    "SERVICEIT_ROUTERAI_PRIVACY_APPROVED",
    "SERVICEIT_VPS_NATIVE_ACTIVATION_UTC",
}
REQUIRED_ENV = {
    RECEIVER: {
        "SERVICEIT_VPS_B2B_RECEIVER_ENABLED": "YES",
        "SERVICEIT_VPS_B2B_GH_WRITERS_DISABLED_ACK": "YES",
        "SERVICEIT_VPS_INTAKE_ENABLED": "NO",
        "SERVICEIT_PG_PASSWORD_FILE": "/run/secrets/serviceit_pg_password",
        "SERVICEIT_VPS_B2B_HMAC_KEY_FILE": "/run/secrets/serviceit_b2b_hmac",
    },
    WRITER: {
        "SERVICEIT_VPS_B2B_RECEIVER_ENABLED": "YES",
        "SERVICEIT_VPS_B2B_WRITER_ENABLED": "YES",
        "SERVICEIT_VPS_B2B_GH_WRITERS_DISABLED_ACK": "YES",
        "SERVICEIT_VPS_INTAKE_ENABLED": "NO",
        "SERVICEIT_VPS_WRITER_MODE": "LIVE",
        "SERVICEIT_VPS_CUTOVER_AUTHORIZED": "YES",
        "SERVICEIT_VPS_OLD_GH_WRITERS_DISABLED_ACK": "YES",
        "SERVICEIT_VPS_POLL_ENABLED": "YES",
        "SERVICEIT_AI_PROVIDER": "routerai",
        "SERVICEIT_WORKER_MODEL_PRIVACY_APPROVED": "YES",
        "SERVICEIT_ROUTERAI_PRIVACY_APPROVED": "YES_1062_21",
        "SERVICEIT_PG_PASSWORD_FILE": "/run/secrets/serviceit_pg_password",
        "SERVICEIT_BITRIX_WEBHOOK_FILE": "/run/secrets/serviceit_bitrix_webhook",
    },
}

class Blocked(Exception):
    pass

def need(value: bool, code: str):
    if not value:
        raise Blocked(code)

def run(argv, *, timeout=30, env=None, check=True):
    try:
        p = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=timeout, env=env, text=True)
    except (OSError, subprocess.TimeoutExpired):
        raise Blocked("DOCKER_COMMAND_TIMEOUT_OR_UNAVAILABLE") from None
    if check and p.returncode != 0:
        raise Blocked("DOCKER_COMMAND_FAILED")
    return p

def inspect(name: str) -> dict:
    p = run(["docker", "inspect", "--type", "container", name])
    doc = json.loads(p.stdout)
    need(isinstance(doc, list) and len(doc) == 1
         and isinstance(doc[0], dict), "CONTAINER_INSPECT_INVALID")
    return doc[0]

def environment(container: dict, name: str) -> dict:
    items = container.get("Config", {}).get("Env", [])
    need(isinstance(items, list), "CONTAINER_ENV_INVALID")
    source = dict(entry.split("=", 1) for entry in items
                  if isinstance(entry, str) and "=" in entry)
    for key, expected in REQUIRED_ENV[name].items():
        need(source.get(key, "NO" if key == "SERVICEIT_VPS_INTAKE_ENABLED" else None)
             == expected, "LIVE_FLAG_OR_SECRET_PATH_MISSING")
    selected = {key: source[key] for key in ALLOWED_ENV if key in source}
    # Inherit only fixed allowlisted non-secret fields. Path-only credentials.
    for key, value in selected.items():
        need(len(value) <= 250 and "\n" not in value and "\r" not in value,
             "CONTAINER_ENV_UNSAFE")
        if any(word in key for word in ("KEY_FILE", "PASSWORD_FILE", "WEBHOOK_FILE")):
            need(value.startswith("/run/secrets/serviceit_"),
                 "SECRET_FILE_PATH_UNEXPECTED")
    return selected

def validate_existing(name: str):
    doc = inspect(name)
    need(doc.get("State", {}).get("Running") is True,
         "EXISTING_CONTAINER_NOT_RUNNING")
    config = doc.get("Config", {})
    host = doc.get("HostConfig", {})
    need(config.get("User") == "10001:10001",
         "EXISTING_USER_DRIFT")
    need(host.get("NetworkMode") == "host",
         "EXISTING_NETWORK_DRIFT")
    need(host.get("ReadonlyRootfs") is True,
         "EXISTING_ROOTFS_DRIFT")
    need(set(m.get("Destination") for m in doc.get("Mounts", []))
         >= MOUNTS[name], "EXISTING_SECRET_MOUNTS_MISSING")
    return doc, environment(doc, name)

def source_probe():
    code = "\n".join((
        "import os,httpx",
        "from leadpilot.serviceit_b2b_positive_control import positive_duplicate_control",
        "from leadpilot.serviceit_vps_pg_queue import secret_file",
        "from leadpilot.bitrix_metadata_audit import validate_webhook",
        "base=validate_webhook(secret_file(dict(os.environ),'SERVICEIT_BITRIX_WEBHOOK'))",
        "with httpx.Client(trust_env=False,follow_redirects=False,timeout=20) as client:",
        "    assert positive_duplicate_control(client,base)",
        "print('PREWRITE_OK')",
    ))
    r = run([
        "docker", "run", "--rm", "--network", "host",
        "--user", "10001:10001", "--read-only",
        "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
        "--volumes-from", WRITER,
        "--env", "SERVICEIT_BITRIX_WEBHOOK_FILE=/run/secrets/serviceit_bitrix_webhook",
        "--entrypoint", "python", IMAGE, "-c", code,
    ], timeout=90)
    need(r.stdout.strip() == "PREWRITE_OK", "PREWRITE_SOURCE_ID_UNVERIFIED")

def start_new(name: str, former: str, variables: dict, candidates: dict):
    receiver = name == RECEIVER
    args = [
        "docker", "run", "-d", "--name", name, "--network", "host",
        "--restart", "unless-stopped",
        "--user", "10001:10001", "--read-only",
        "--init", "--tmpfs", "/tmp:size=32m,mode=1777",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "128", "--memory", "400m",
        "--volumes-from", former,
        "--label", "serviceit.b2b.safe_cutover=20261110",
    ]
    for key in sorted(variables):
        args.extend(["--env", key + "=" + variables[key]])
    args.extend(["--entrypoint", "python", IMAGE])
    args += (["-m", "uvicorn", "leadpilot.serviceit_vps_b2b_ingress:app",
              "--host", "127.0.0.1", "--port", "18781",
              "--workers", "1", "--no-access-log"]
             if receiver else ["-m", "leadpilot.serviceit_vps_b2b_bridge"])
    result = run(args, timeout=50)
    candidate_id = result.stdout.strip()
    need(re.fullmatch(r"[a-f0-9]{64}", candidate_id) is not None,
         "NEW_CONTAINER_ID_UNVERIFIED")
    candidates[name] = candidate_id
    current = inspect(name)
    need(current.get("Id") == candidate_id
         and current.get("State", {}).get("Running") is True,
         "NEW_CONTAINER_NOT_RUNNING")

def check_receiver():
    for _ in range(12):
        try:
            with urlopen("http://127.0.0.1:18781/health", timeout=2) as resp:
                data = json.loads(resp.read(900))
            if (resp.status == 200 and data.get("status") == "B2B_INGRESS_ALIVE"
                    and data.get("source_enabled") is True
                    and data.get("crm_writes") == 0):
                return
        except Exception:
            time.sleep(2)
    raise Blocked("NEW_RECEIVER_HEALTH_FAILED")

def rollback(backups, original, candidates):
    """Restore only the recorded original IDs; never remove an unknown container."""
    def existing(name):
        result = run(["docker", "inspect", "--type", "container", name], check=False)
        if result.returncode != 0:
            return None
        docs = json.loads(result.stdout)
        need(isinstance(docs, list) and len(docs) == 1
             and isinstance(docs[0], dict), "ROLLBACK_INSPECT_INVALID")
        return docs[0]

    try:
        # If rename failed with an uncertain result, an unrecorded original
        # must still be present under its original name; never claim recovery
        # solely because there were no recorded backups.
        for name, old in original.items():
            if name not in backups:
                current = existing(name)
                need(current is not None and current.get("Id") == old.get("Id")
                     and current.get("Image") == old.get("Image")
                     and current.get("State", {}).get("Running") is True,
                     "ROLLBACK_UNRECORDED_ORIGINAL_UNVERIFIED")
        # Validate every rollback witness before performing ANY destructive action.
        for name, backup in backups.items():
            old = original[name]
            saved = existing(backup)
            need(saved is not None and saved.get("Id") == old.get("Id")
                 and saved.get("Image") == old.get("Image"),
                 "ROLLBACK_ORIGINAL_ID_MISMATCH")
            current = existing(name)
            need(current is None or (
                candidates.get(name) is not None
                and current.get("Id") == candidates[name]
                and current.get("Id") != old.get("Id")),
                "ROLLBACK_UNKNOWN_LIVE_CONTAINER")
        for name in (WRITER, RECEIVER):
            if name in backups:
                current = existing(name)
                if current is not None:
                    need(current.get("Id") == candidates.get(name),
                         "ROLLBACK_CANDIDATE_CHANGED")
                    # Use exact IDs, not names, to avoid deleting a renamed original.
                    run(["docker", "rm", "-f", candidates[name]])
        for name in (RECEIVER, WRITER):
            if name in backups:
                old = original[name]
                saved = existing(backups[name])
                need(saved is not None and saved.get("Id") == old.get("Id")
                     and saved.get("Image") == old.get("Image"),
                     "ROLLBACK_ORIGINAL_CHANGED")
                run(["docker", "rename", old["Id"], name])
                if saved.get("State", {}).get("Running") is not True:
                    run(["docker", "start", old["Id"]])
                restored = inspect(name)
                need(restored.get("Id") == old.get("Id")
                     and restored.get("Image") == old.get("Image")
                     and restored.get("State", {}).get("Running") is True,
                     "ROLLBACK_RESTORE_UNVERIFIED")
        return True
    except Exception:
        return False

def main():
    ref = os.environ.get("SERVICEIT_B2B_DEPLOY_RUN_ID", "")
    need(re.fullmatch(r"[0-9]{7,16}", ref) is not None, "RUN_ID_INVALID")
    need(os.geteuid() != 0, "NONROOT_REQUIRED")
    source = Path.home() / "serviceit/staging/b2b-direct-image-42791235235/source"
    need((source/"leadpilot/serviceit_b2b_positive_control.py").is_file(),
         "STAGED_RELEASE_MISSING")
    core = inspect(CORE)
    need(core.get("State", {}).get("Running") is True, "CORE_UNHEALTHY")
    original = {}
    variables = {}
    for name in (RECEIVER, WRITER):
        original[name], variables[name] = validate_existing(name)
    image_id = run(["docker", "image", "inspect", "-f", "{{.Id}}", IMAGE]).stdout.strip()
    need(re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) is not None,
         "NEW_IMAGE_NOT_VERIFIED")
    need(all(doc.get("Image") != image_id for doc in original.values()),
         "IMAGE_ALREADY_RUNNING")
    source_probe()
    print("B2BLIVE_PREWRITE=YES", flush=True)
    # Docker commit is not supported by every production storage/backend setup.
    # Keep the ORIGINAL stopped Docker containers, including their root filesystems,
    # env, and mounts, as rollback checkpoints. Never delete or recreate originals.
    # The rollback() path renames and restarts the exact original containers.
    for name in (RECEIVER, WRITER):
        current = inspect(name)
        need(current.get("Id") == original[name].get("Id")
             and current.get("State", {}).get("Running") is True,
             "ORIGINAL_CHANGED_BEFORE_CUTOVER")
        backup = name.replace("-1", "-rollback-" + ref)
        need(run(["docker", "inspect", "--type", "container", backup],
                 check=False).returncode != 0,
             "ROLLBACK_NAME_ALREADY_EXISTS")
    print("B2BLIVE_ORIGINAL_CONTAINERS_READY=YES", flush=True)
    backups = {}
    candidates = {}
    try:
        for name in (WRITER, RECEIVER):
            backup = name.replace("-1", "-rollback-" + ref)
            old_id = original[name]["Id"]
            run(["docker", "rename", old_id, backup])
            backups[name] = backup
            need(inspect(backup).get("Id") == old_id,
                 "ROLLBACK_SNAPSHOT_ID_DRIFT")
            run(["docker", "stop", "--time", "20", old_id], timeout=40)
        start_new(RECEIVER, backups[RECEIVER], variables[RECEIVER], candidates)
        check_receiver()
        start_new(WRITER, backups[WRITER], variables[WRITER], candidates)
        time.sleep(5)
        need(inspect(WRITER).get("State",{}).get("Running") is True,
             "NEW_WRITER_EXITED")
        need(inspect(CORE).get("Id") == core.get("Id")
             and inspect(CORE).get("State",{}).get("Running") is True,
             "CORE_STATE_CHANGED")
        print("B2BLIVE_NEW_CONTAINERS=YES",flush=True)
        print("B2BLIVE_BACKUP_CONTAINERS_PRESERVED=YES",flush=True)
        print("B2BLIVE_ROLLBACK=NOT_NEEDED",flush=True)
        return 0
    except Exception:
        good = rollback(backups, original, candidates)
        print("B2BLIVE_NEW_CONTAINERS=NO",flush=True)
        print("B2BLIVE_ROLLBACK="+("YES" if good else "FAILED"),flush=True)
        return 2

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("B2BLIVE_DEPLOY_BLOCKED=YES",flush=True)
        raise SystemExit(2)
