#!/usr/bin/env python3
"""Guarded B2B-only production container promotion with preserved rollback containers.

Operates through existing Docker permissions; never reads or logs secret values.
Only receiver/writer are touched. New image must independently pass the live
read-only Bitrix source identity check before old containers are stopped.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import socket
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
    _positive_source_probe(IMAGE, WRITER)


def _positive_source_probe(image_ref, volumes_ref):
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
        "docker", "run", "--rm", "--network", "host", "--pull", "never",
        "--user", "10001:10001", "--read-only",
        "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
        "--volumes-from", volumes_ref + ":ro",
        "--env", "SERVICEIT_BITRIX_WEBHOOK_FILE=/run/secrets/serviceit_bitrix_webhook",
        "--entrypoint", "python", image_ref, "-B", "-c", code,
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


CLASSIFIER = "b2b_email_opportunity_bridge.py"
CLASSIFIER_ROLES = {RECEIVER: "receiver", WRITER: "writer"}
CLASSIFIER_HASH_CODE = (
    "import hashlib;from pathlib import Path;"
    "print(hashlib.sha256(Path('/app/leadpilot/b2b_email_opportunity_bridge.py').read_bytes()).hexdigest())"
)


def classifier_image_hash(image_id):
    return run([
        "docker", "run", "--rm", "--network", "none", "--pull", "never",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "10001:10001", "--entrypoint", "python",
        image_id, "-B", "-c", CLASSIFIER_HASH_CODE,
    ], timeout=90).stdout.strip()


def classifier_image_id(ref):
    return run(["docker", "image", "inspect", "-f", "{{.Id}}", ref]).stdout.strip()


def classifier_layers(ref):
    layers = json.loads(run([
        "docker", "image", "inspect", "-f", "{{json .RootFS.Layers}}", ref,
    ]).stdout)
    need(isinstance(layers, list) and bool(layers)
         and all(isinstance(layer, str)
                 and re.fullmatch(r"sha256:[a-f0-9]{64}", layer) for layer in layers),
         "CLASSIFIER_IMAGE_LAYERS_UNVERIFIED")
    return layers


def classifier_image_runtime_config(ref):
    """Return image defaults in memory only; never emit values in diagnostics."""
    try:
        config = json.loads(run([
            "docker", "image", "inspect", "-f", "{{json .Config}}", ref,
        ]).stdout)
    except (ValueError, TypeError):
        raise Blocked("CLASSIFIER_IMAGE_CONFIG_UNVERIFIED") from None
    need(isinstance(config, dict) and bool(config),
         "CLASSIFIER_IMAGE_CONFIG_UNVERIFIED")
    # Legacy Image is a parent-reference field, not a launch default.
    config.pop("Image", None)
    need(config.get("OnBuild") in (None, []),
         "CLASSIFIER_IMAGE_ONBUILD_UNSAFE")
    return config


def _verify_classifier_originals(expected, old_sha, roles):
    """Check audited live IDs and their immutable local image bytes."""
    for name in roles:
        container_id, image_id = expected[name]
        live = inspect(name)
        need(live.get("Id") == container_id and live.get("Image") == image_id
             and live.get("State", {}).get("Running") is True
             and not live.get("State", {}).get("Restarting"),
             "CLASSIFIER_ORIGINAL_ID_DRIFT")
        need(classifier_image_id(image_id) == image_id,
             "CLASSIFIER_ORIGINAL_IMAGE_DRIFT")
        live_sha = run([
            "docker", "exec", container_id, "python", "-B", "-c", CLASSIFIER_HASH_CODE,
        ], timeout=60).stdout.strip()
        need(live_sha == old_sha and classifier_image_hash(image_id) == old_sha,
             "CLASSIFIER_ORIGINAL_SOURCE_DRIFT")


def verify_classifier_originals(expected, old_sha):
    """Preserve the existing two-service production verification contract."""
    return _verify_classifier_originals(expected, old_sha, CLASSIFIER_ROLES)


def prepare_classifier_candidates(stage, run_id, expected, old_sha, new_sha):
    """Prepare receiver/writer only, preserving the existing release contract."""
    return _prepare_classifier_images(stage, run_id, expected, old_sha, new_sha,
                                      CLASSIFIER_ROLES, verify_classifier_originals)


def prepare_classifier_three_service_candidates(stage, run_id, expected, old_sha, new_sha):
    """Prepare all three exact role-specific images; never activate them.

    This opt-in helper is not selected by any workflow or live entrypoint.
    Coordinator activation still requires the existing Compose image pin,
    shared lock, write fencing and a joint versioned rollback witness.
    """
    roles = {**CLASSIFIER_ROLES, CORE: "coordinator"}

    def verify(expected, digest):
        return _verify_classifier_originals(expected, digest, roles)

    return _prepare_classifier_images(stage, run_id, expected, old_sha, new_sha,
                                      roles, verify)


def _prepare_classifier_images(stage, run_id, expected, old_sha, new_sha,
                               roles, verify):
    """Build role-specific candidates only; never stop, rename or start live services.

    The caller must supply independently audited container/image IDs and exact
    reviewed file hashes. This helper is not a promotion or a production gate:
    the existing guarded workflow must still attest current config, queue,
    rollback and candidate behavior before any cutover.
    """
    need(re.fullmatch(r"[0-9]{7,16}", run_id) is not None
         and all(re.fullmatch(r"[a-f0-9]{64}", value) for value in (old_sha, new_sha))
         and old_sha != new_sha, "CLASSIFIER_RELEASE_INPUT_INVALID")
    need(set(expected) == set(roles)
         and all(isinstance(value, tuple) and len(value) == 2
                 and re.fullmatch(r"[a-f0-9]{64}", value[0])
                 and re.fullmatch(r"sha256:[a-f0-9]{64}", value[1])
                 for value in expected.values())
         and len({value[0] for value in expected.values()}) == len(roles),
         "CLASSIFIER_BASELINE_INPUT_INVALID")
    stage = Path(stage)
    source = stage / CLASSIFIER
    need(stage.is_dir() and not stage.is_symlink()
         and stage.stat().st_uid == os.geteuid()
         and stage.stat().st_mode & 0o077 == 0
         and source.is_file() and not source.is_symlink()
         and source.stat().st_uid == os.geteuid()
         and 0 < source.stat().st_size <= 190000,
         "CLASSIFIER_STAGE_UNTRUSTED")
    data = source.read_bytes()
    need(hashlib.sha256(data).hexdigest() == new_sha,
         "CLASSIFIER_STAGED_SOURCE_DRIFT")
    verify(expected, old_sha)
    baseline_configs = {name: classifier_image_runtime_config(expected[name][1])
                        for name in roles}
    tags = {}
    for name, role in roles.items():
        baseline = f"serviceit-b2b-{role}:classifier-base-{run_id}"
        target = f"serviceit-b2b-{role}:classifier-candidate-{run_id}"
        for tag in (baseline, target):
            need(run(["docker", "image", "inspect", tag], check=False).returncode != 0,
                 "CLASSIFIER_RELEASE_TAG_ALREADY_EXISTS")
        tags[name] = (baseline, target)

    candidates = {}
    for name, role in roles.items():
        _, image_id = expected[name]
        baseline, target = tags[name]
        build = stage / ("classifier-build-" + role)
        build.mkdir(mode=0o700, exist_ok=False)
        (build / CLASSIFIER).write_bytes(data)
        dockerfile = build / "Dockerfile"
        dockerfile.write_text(
            "FROM " + baseline + "\nCOPY --chmod=0444 " + CLASSIFIER
            + " /app/leadpilot/" + CLASSIFIER + "\n", encoding="utf-8")
        base_layers = classifier_layers(image_id)
        run(["docker", "tag", image_id, baseline])
        need(classifier_image_id(baseline) == image_id,
             "CLASSIFIER_BASE_TAG_DRIFT")
        run(["docker", "build", "--network", "none", "--pull=false", "--no-cache",
             "--tag", target, "-f", str(dockerfile), str(build)], timeout=250)
        candidate = classifier_image_id(target)
        need(re.fullmatch(r"sha256:[a-f0-9]{64}", candidate) is not None
             and candidate != image_id and classifier_image_id(baseline) == image_id,
             "CLASSIFIER_CANDIDATE_ID_UNVERIFIED")
        layers = classifier_layers(candidate)
        need(len(layers) == len(base_layers) + 1 and layers[:-1] == base_layers,
             "CLASSIFIER_CANDIDATE_PARENT_DRIFT")
        need(classifier_image_runtime_config(candidate) == baseline_configs[name],
             "CLASSIFIER_CANDIDATE_CONFIG_DRIFT")
        need(classifier_image_hash(candidate) == new_sha,
             "CLASSIFIER_CANDIDATE_SOURCE_DRIFT")
        candidates[name] = candidate
    verify(expected, old_sha)
    for name, (_, target) in tags.items():
        need(classifier_image_id(target) == candidates[name],
             "CLASSIFIER_CANDIDATE_TAG_DRIFT")
        need(classifier_image_runtime_config(expected[name][1]) == baseline_configs[name]
             and classifier_image_runtime_config(candidates[name]) == baseline_configs[name],
             "CLASSIFIER_CANDIDATE_CONFIG_DRIFT")
    return candidates



def verify_classifier_container_candidate(name, original_id, original_image,
                                          candidate_id, candidate_image):
    """Read-only fail-closed gate for a created, never-started candidate.

    Compare the actual Docker configuration, not just image defaults or a list
    of known environment variables. Values stay in memory and error codes never
    contain them. The caller must re-attest after creation and immediately
    before cutover; this function alone does not authorize or perform a start.
    """
    need(name in CLASSIFIER_ROLES
         and all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
                 for value in (original_id, candidate_id))
         and original_id != candidate_id
         and all(isinstance(value, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", value)
                 for value in (original_image, candidate_image))
         and original_image != candidate_image,
         "CLASSIFIER_CONTAINER_BASELINE_INVALID")
    original, _ = validate_existing(name)
    candidate = inspect(candidate_id)
    need(original.get("Id") == original_id
         and original.get("Image") == original_image,
         "CLASSIFIER_ORIGINAL_ID_DRIFT")
    need(candidate.get("Id") == candidate_id
         and candidate.get("Image") == candidate_image,
         "CLASSIFIER_CANDIDATE_CONTAINER_ID_DRIFT")
    state = candidate.get("State", {})
    need(isinstance(state, dict) and state.get("Status") == "created"
         and state.get("Running") is False
         and state.get("Restarting") is False
         and candidate.get("RestartCount") == 0,
         "CLASSIFIER_CANDIDATE_NOT_PRISTINE")

    def runtime(doc):
        config, host = doc.get("Config"), doc.get("HostConfig")
        need(isinstance(config, dict) and isinstance(host, dict)
             and {"Image", "Hostname", "Env", "Entrypoint", "Cmd", "User",
                  "WorkingDir", "Labels"}.issubset(config)
             and {"NetworkMode", "ReadonlyRootfs", "RestartPolicy",
                  "Memory", "PidsLimit", "SecurityOpt", "CapDrop"}.issubset(host)
             and host["NetworkMode"] == "host"
             and host["ReadonlyRootfs"] is True,
             "CLASSIFIER_CONTAINER_CONFIG_INCOMPLETE")
        # Image is the one intentional change, attested by top-level immutable
        # image ID above. Docker's default hostname derives from container ID.
        config = dict(config)
        config.pop("Image")
        if config["Hostname"] == doc["Id"][:12]:
            config["Hostname"] = ("docker-default-hostname",)
        return config, host

    old_config, old_host = runtime(original)
    new_config, new_host = runtime(candidate)
    need(old_config == new_config, "CLASSIFIER_CONTAINER_CONFIG_DRIFT")
    need(old_host == new_host, "CLASSIFIER_CONTAINER_HOST_CONFIG_DRIFT")

    def mounts(doc):
        entries = doc.get("Mounts")
        need(isinstance(entries, list) and all(isinstance(item, dict)
             and {"Type", "Source", "Destination", "RW"}.issubset(item)
             and isinstance(item["Destination"], str)
             and isinstance(item["RW"], bool) for item in entries),
             "CLASSIFIER_CONTAINER_MOUNTS_INCOMPLETE")
        mapped = {item["Destination"]: item for item in entries}
        need(len(mapped) == len(entries) and MOUNTS[name].issubset(mapped)
             and all(mapped[key]["RW"] is False for key in MOUNTS[name]),
             "CLASSIFIER_CONTAINER_SECRET_MOUNT_UNSAFE")
        return mapped

    need(mounts(original) == mounts(candidate), "CLASSIFIER_CONTAINER_MOUNTS_DRIFT")
    need(isinstance(original.get("Path"), str) and bool(original["Path"])
         and isinstance(original.get("Args"), list)
         and original.get("Path") == candidate.get("Path")
         and original.get("Args") == candidate.get("Args"),
         "CLASSIFIER_CONTAINER_COMMAND_DRIFT")
    # Host networking must not conceal a second attached network. Endpoint
    # state itself is intentionally not compared for an unstarted container.
    for doc in (original, candidate):
        networks = doc.get("NetworkSettings", {}).get("Networks")
        need(isinstance(networks, dict) and set(networks) == {"host"},
             "CLASSIFIER_CONTAINER_NETWORK_DRIFT")
    return candidate_id



def classifier_candidate_create_payload(original, name, candidate_image):
    """Clone the inspected launch configuration; never put env in argv/logs.

    Unsupported volume creation is deliberately blocked. A new candidate is
    created but never started by this preparation path.
    """
    need(name in CLASSIFIER_ROLES
         and re.fullmatch(r"sha256:[a-f0-9]{64}", candidate_image) is not None
         and original.get("Image") != candidate_image,
         "CLASSIFIER_CREATE_IMAGE_INVALID")
    config, host = original.get("Config"), original.get("HostConfig")
    need(isinstance(config, dict) and isinstance(host, dict)
         and isinstance(original.get("Id"), str)
         and re.fullmatch(r"[a-f0-9]{64}", original["Id"]) is not None
         and {"Image", "Hostname", "Env", "Entrypoint", "Cmd", "User",
              "WorkingDir", "Labels"}.issubset(config)
         and {"NetworkMode", "ReadonlyRootfs", "RestartPolicy",
              "Memory", "PidsLimit", "SecurityOpt", "CapDrop"}.issubset(host)
         and host["NetworkMode"] == "host"
         and host["ReadonlyRootfs"] is True
         and not host.get("AutoRemove") and not host.get("Privileged"),
         "CLASSIFIER_CREATE_CONFIG_UNSAFE")
    mounts = original.get("Mounts")
    need(isinstance(mounts, list)
         and all(isinstance(item, dict)
                 and item.get("Type") in ("bind", "tmpfs")
                 and isinstance(item.get("Destination"), str)
                 and isinstance(item.get("RW"), bool) for item in mounts)
         and not config.get("Volumes"),
         "CLASSIFIER_CREATE_VOLUME_UNSUPPORTED")
    mapped = {item["Destination"]: item for item in mounts}
    need(len(mapped) == len(mounts) and MOUNTS[name].issubset(mapped)
         and all(mapped[key]["RW"] is False for key in MOUNTS[name]),
         "CLASSIFIER_CREATE_SECRET_MOUNT_UNSAFE")
    # Keep all inspected launch fields. A default hostname is generated by
    # Docker for the new container; an explicit hostname is preserved.
    payload = dict(config)
    payload["Image"] = candidate_image
    if payload["Hostname"] == original["Id"][:12]:
        payload["Hostname"] = ""
    payload["HostConfig"] = dict(host)
    return payload


def _docker_create_local(candidate_name, payload):
    """One local Engine API create, no retries and no response/body logging."""
    need(not os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT"),
         "CLASSIFIER_CREATE_DOCKER_CONTEXT_OVERRIDE")
    endpoint = run(["docker", "context", "inspect", "--format",
                    "{{.Endpoints.docker.Host}}"]).stdout.strip()
    need(endpoint == "unix:///var/run/docker.sock",
         "CLASSIFIER_CREATE_DOCKER_ENDPOINT_UNVERIFIED")

    class LocalConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect("/var/run/docker.sock")

    connection = LocalConnection("localhost", timeout=40)
    try:
        # Docker receives existing env values only over its local socket.
        # Do not log request/response, and do not retry an uncertain create.
        connection.request("POST", "/containers/create?name=" + candidate_name,
                           body=json.dumps(payload).encode("utf-8"),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read(65537)
        need(response.status == 201 and len(data) <= 65536,
             "CLASSIFIER_CREATE_ENGINE_REJECTED")
        result = json.loads(data)
        need(isinstance(result, dict)
             and isinstance(result.get("Id"), str)
             and re.fullmatch(r"[a-f0-9]{64}", result["Id"]) is not None
             and not result.get("Warnings"),
             "CLASSIFIER_CREATE_RESPONSE_UNVERIFIED")
        return result["Id"]
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        raise Blocked("CLASSIFIER_CREATE_RESULT_UNCERTAIN") from None
    finally:
        connection.close()


def create_classifier_container_candidate(name, run_id, original_id,
                                          original_image, candidate_image):
    """Create and verify one pristine candidate; no cutover or service start.

    A failed or uncertain creation is left for exact-ID read-only inspection;
    never automatically retry or remove a container on an uncertain response.
    """
    need(name in CLASSIFIER_ROLES
         and re.fullmatch(r"[0-9]{7,16}", run_id) is not None
         and re.fullmatch(r"[a-f0-9]{64}", original_id) is not None
         and re.fullmatch(r"sha256:[a-f0-9]{64}", original_image) is not None
         and re.fullmatch(r"sha256:[a-f0-9]{64}", candidate_image) is not None
         and original_image != candidate_image,
         "CLASSIFIER_CREATE_BASELINE_INVALID")
    original, _ = validate_existing(name)
    need(original.get("Id") == original_id
         and original.get("Image") == original_image
         and classifier_image_id(candidate_image) == candidate_image,
         "CLASSIFIER_CREATE_BASELINE_DRIFT")
    candidate_name = name.removesuffix("-1") + "-classifier-candidate-" + run_id
    need(run(["docker", "inspect", "--type", "container", candidate_name],
             check=False).returncode != 0, "CLASSIFIER_CREATE_NAME_EXISTS")
    payload = classifier_candidate_create_payload(original, name, candidate_image)
    candidate_id = _docker_create_local(candidate_name, payload)
    need(inspect(candidate_name).get("Id") == candidate_id,
         "CLASSIFIER_CREATE_NAME_ID_DRIFT")
    return verify_classifier_container_candidate(
        name, original_id, original_image, candidate_id, candidate_image)


def candidate_source_probe(original_id, original_image, candidate_image):
    """Run the read-only Bitrix proof in the exact new writer image."""
    need(isinstance(original_id, str)
         and re.fullmatch(r"[a-f0-9]{64}", original_id) is not None
         and all(isinstance(value, str)
                 and re.fullmatch(r"sha256:[a-f0-9]{64}", value)
                 for value in (original_image, candidate_image))
         and original_image != candidate_image,
         "CLASSIFIER_PROBE_INPUT_INVALID")

    def attest():
        doc, _ = validate_existing(WRITER)
        need(doc.get("Id") == original_id and doc.get("Image") == original_image
             and classifier_image_id(candidate_image) == candidate_image,
             "CLASSIFIER_PROBE_ID_DRIFT")
        mounts = doc.get("Mounts", [])
        need(all(sum(1 for item in mounts
                     if item.get("Destination") == key and item.get("RW") is False) == 1
                 for key in MOUNTS[WRITER]),
             "CLASSIFIER_PROBE_SECRET_MOUNT_UNSAFE")

    attest()
    _positive_source_probe(candidate_image, original_id)
    attest()


def classifier_queue_preflight(original_id, original_image, *, running=True):
    """Sample the exact B2B intake queue with a read-only PG transaction.

    A sample is not a lock. Call again after BOTH original services have
    stopped and before starting either candidate. A nonzero/unknown result
    blocks promotion; never reset an intake row or repeat a CRM POST.
    """
    need(isinstance(original_id, str)
         and re.fullmatch(r"[a-f0-9]{64}", original_id) is not None
         and isinstance(original_image, str)
         and re.fullmatch(r"sha256:[a-f0-9]{64}", original_image) is not None
         and type(running) is bool,
         "CLASSIFIER_QUEUE_BASELINE_INVALID")

    def attest():
        doc = inspect(original_id)
        need(doc.get("Id") == original_id and doc.get("Image") == original_image
             and doc.get("State", {}).get("Running") is running
             and doc.get("State", {}).get("Restarting") is False
             and classifier_image_id(original_image) == original_image,
             "CLASSIFIER_QUEUE_BASELINE_DRIFT")
        need(doc.get("Config", {}).get("User") == "10001:10001"
             and doc.get("HostConfig", {}).get("NetworkMode") == "host"
             and doc.get("HostConfig", {}).get("ReadonlyRootfs") is True,
             "CLASSIFIER_QUEUE_RUNTIME_UNVERIFIED")
        environment(doc, WRITER)
        mounts = doc.get("Mounts", [])
        need(all(sum(1 for item in mounts
                     if item.get("Destination") == key and item.get("RW") is False) == 1
                 for key in MOUNTS[WRITER]),
             "CLASSIFIER_QUEUE_SECRET_MOUNT_UNSAFE")
        env = dict(item.split("=", 1) for item in doc["Config"]["Env"]
                   if isinstance(item, str) and "=" in item)
        for key, value in (("SERVICEIT_PG_HOST", "127.0.0.1"),
                           ("SERVICEIT_PG_PORT", "5432"),
                           ("SERVICEIT_PG_DB", "leadgen"),
                           ("SERVICEIT_PG_USER", "leadgen")):
            need(env.get(key, value) == value, "CLASSIFIER_QUEUE_PG_TARGET_DRIFT")

    attest()
    code = "\n".join((
        "import os",
        "from leadpilot.serviceit_vps_pg_queue import db",
        "with db(dict(os.environ)) as conn, conn.transaction():",
        "    conn.execute('SET TRANSACTION READ ONLY')",
        "    conn.execute(\"SET LOCAL statement_timeout = '10s'\")",
        "    if conn.execute('SHOW transaction_read_only').fetchone() != ('on',):",
        "        raise RuntimeError('QUEUE_NOT_READ_ONLY')",
        "    row = conn.execute(\"SELECT count(*) FILTER (WHERE state='PENDING'), count(*) FILTER (WHERE state='POST_UNCERTAIN') FROM serviceit_vps_b2b_inbox\").fetchone()",
        "    if not isinstance(row, tuple) or len(row) != 2 or any(type(n) is not int or n < 0 for n in row):",
        "        raise RuntimeError('QUEUE_COUNTS_UNVERIFIED')",
        "    print('QUEUE_EMPTY' if row == (0, 0) else 'QUEUE_NOT_EMPTY')",
    ))
    result = run([
        "docker", "run", "--rm", "--network", "host", "--pull", "never",
        "--user", "10001:10001", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--volumes-from", original_id + ":ro",
        "--env", "SERVICEIT_PG_HOST=127.0.0.1",
        "--env", "SERVICEIT_PG_PORT=5432",
        "--env", "SERVICEIT_PG_DB=leadgen",
        "--env", "SERVICEIT_PG_USER=leadgen",
        "--env", "SERVICEIT_PG_PASSWORD_FILE=/run/secrets/serviceit_pg_password",
        "--entrypoint", "python", original_image, "-B", "-c", code,
    ], timeout=45)
    attest()
    need(result.stdout.strip() == "QUEUE_EMPTY",
         "CLASSIFIER_QUEUE_NOT_QUIESCENT_OR_UNVERIFIED")


def prepare_guarded_classifier_release(stage, run_id, expected, old_sha, new_sha):
    """Compose the pre-cutover gates; no worker start or live replacement.

    Writes new local images and pristine candidate containers only.
    A separate fresh queue/snapshot gate is still required.
    """
    core = inspect(CORE)
    core_id = core.get("Id")
    need(isinstance(core_id, str) and re.fullmatch(r"[a-f0-9]{64}", core_id)
         and core.get("State", {}).get("Running") is True,
         "CLASSIFIER_PREP_CORE_UNHEALTHY")
    classifier_queue_preflight(*expected[WRITER])
    images = prepare_classifier_candidates(stage, run_id, expected, old_sha, new_sha)
    candidate_source_probe(*expected[WRITER], images[WRITER])
    containers = {}
    for name in (RECEIVER, WRITER):
        containers[name] = create_classifier_container_candidate(
            name, run_id, *expected[name], images[name])
    verify_classifier_originals(expected, old_sha)
    for name in (RECEIVER, WRITER):
        verify_classifier_container_candidate(
            name, *expected[name], containers[name], images[name])
        need(classifier_image_hash(images[name]) == new_sha,
             "CLASSIFIER_PREP_FINAL_SOURCE_DRIFT")
    classifier_queue_preflight(*expected[WRITER])
    current = inspect(CORE)
    need(current.get("Id") == core_id
         and current.get("State", {}).get("Running") is True,
         "CLASSIFIER_PREP_CORE_CHANGED")
    return images, containers




def _classifier_coordinator_compose_context(expected, *, running=True):
    """Resolve the exact Compose project, including an explicitly fenced original."""
    need(type(running) is bool, "CLASSIFIER_CORE_PIN_RUNNING_MODE_INVALID")
    root = Path.home() / "serviceit"
    pin = root / "config/native-five-minute-core-image.compose.yml"
    envfile = root / "config/vps.env"
    for private in (pin, envfile):
        need(private.is_file() and not private.is_symlink()
             and private.stat().st_uid == os.geteuid()
             and private.stat().st_mode & 0o077 == 0,
             "CLASSIFIER_CORE_PIN_PRIVATE_FILE_REQUIRED")

    def get_paths():
        live = inspect(CORE)
        labels = live.get("Config", {}).get("Labels", {})
        state = live.get("State", {})
        need(live.get("Id") == expected[0] and live.get("Image") == expected[1]
             and state.get("Running") is running
             and (running or (state.get("Status") == "exited"
                  and all(state.get(key) is False for key in ("Restarting", "Paused", "Dead"))))
             and isinstance(labels, dict)
             and labels.get("com.docker.compose.project") == "serviceit-leadgen-vps"
             and labels.get("com.docker.compose.service") == "coordinator",
             "CLASSIFIER_CORE_PIN_IDENTITY_DRIFT")
        raw = labels.get("com.docker.compose.project.config_files")
        need(isinstance(raw, str), "CLASSIFIER_CORE_PIN_LABEL_MISSING")
        paths = [Path(v.strip()) for v in raw.split(",") if v.strip()]
        need(2 <= len(paths) <= 12 and pin in paths[1:]
             and len(paths) == len(set(paths))
             and all(p.is_absolute() and p.is_file() and not p.is_symlink()
                     and p.resolve().is_relative_to(root.resolve()) for p in paths),
             "CLASSIFIER_CORE_PIN_PATHS_UNTRUSTED")
        return paths

    def render(paths):
        cmd = ["docker", "compose", "--env-file", str(envfile)]
        for p in paths:
            cmd.extend(("-f", str(p)))
        try:
            result = json.loads(run(cmd + ["config", "--format", "json"]).stdout)
        except (ValueError, TypeError):
            raise Blocked("CLASSIFIER_CORE_PIN_RENDER_INVALID") from None
        need(isinstance(result, dict) and isinstance(result.get("services"), dict)
             and isinstance(result["services"].get("coordinator"), dict),
             "CLASSIFIER_CORE_PIN_RENDER_INVALID")
        return result

    return get_paths, render, pin


def _classifier_compose_witness_digest(paths, rendered):
    # This digest stays in the private staging directory; never log it or
    # serialize the underlying rendered configuration, which may contain secrets.
    payload = json.dumps({"paths": [str(p) for p in paths], "rendered": rendered},
                         sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return (hashlib.sha256(payload.encode("ascii")).hexdigest() + "\n").encode("ascii")


def _attest_classifier_coordinator_compose_for_promotion(stage, witness, *, running=True,
                                                        rollback=False,
                                                        active_candidate_id=None):
    """Read-only recheck of whole-project Compose before a pin transition.

    A fenced pre-start rollback is allowed only while the exact original
    coordinator is stopped and the live candidate pin is still applied.
    Compare both renders with the original immutable whole-project digest.
    A separate read-only post-start mode binds the new exact container ID.
    """
    need(type(rollback) is bool and (not rollback or running is False),
         "CLASSIFIER_CORE_COMPOSE_ROLLBACK_MODE_INVALID")
    need(active_candidate_id is None or
         (running is True and rollback is False
          and isinstance(active_candidate_id, str)
          and re.fullmatch(r"[a-f0-9]{64}", active_candidate_id)
          and active_candidate_id != witness["original_id"]),
         "CLASSIFIER_CORE_COMPOSE_ACTIVE_ID_INVALID")
    import stat
    stage = Path(stage)
    digest_path = stage / "coordinator-compose-original.sha256"
    try:
        fd = os.open(digest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            need(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid()
                 and meta.st_mode & 0o077 == 0 and meta.st_nlink == 1
                 and meta.st_size == 65,
                 "CLASSIFIER_CORE_COMPOSE_WITNESS_UNTRUSTED")
            digest = stream.read(66)
    except OSError:
        raise Blocked("CLASSIFIER_CORE_COMPOSE_WITNESS_UNTRUSTED") from None
    need(re.fullmatch(rb"[a-f0-9]{64}\n", digest),
         "CLASSIFIER_CORE_COMPOSE_WITNESS_UNTRUSTED")
    expected = ((witness["original_id"], witness["original_image"])
                if active_candidate_id is None
                else (active_candidate_id, witness["candidate_image"]))
    get_paths, render, pin = _classifier_coordinator_compose_context(expected, running=running)
    paths = get_paths()
    before = render(paths)
    if rollback or active_candidate_id is not None:
        need(before["services"]["coordinator"].get("image") == witness["candidate_image"]
             and before["services"]["coordinator"].get("pull_policy") == "never",
             "CLASSIFIER_CORE_COMPOSE_ROLLBACK_LIVE_DRIFT")
        # Normalize only the one permitted image change; everything else
        # must still match the original whole-project witness.
        before["services"]["coordinator"]["image"] = witness["original_image"]
        need(_classifier_compose_witness_digest(paths, before) == digest,
             "CLASSIFIER_CORE_COMPOSE_ORIGINAL_DRIFT")
        trial_pin = stage / "coordinator-pin-original.yml"
        trial = render([trial_pin if p == pin else p for p in paths])
        need(trial == before, "CLASSIFIER_CORE_COMPOSE_ROLLBACK_TRIAL_DRIFT")
        before["services"]["coordinator"]["image"] = witness["candidate_image"]
        need(get_paths() == paths and render(paths) == before,
             "CLASSIFIER_CORE_COMPOSE_ROLLBACK_LIVE_DRIFT")
        return
    need(_classifier_compose_witness_digest(paths, before) == digest
         and before["services"]["coordinator"].get("image") == expected[1]
         and before["services"]["coordinator"].get("pull_policy") == "never",
         "CLASSIFIER_CORE_COMPOSE_ORIGINAL_DRIFT")
    trial_pin = stage / "coordinator-pin-candidate.yml"
    trial = render([trial_pin if p == pin else p for p in paths])
    before["services"]["coordinator"]["image"] = witness["candidate_image"]
    need(trial == before, "CLASSIFIER_CORE_COMPOSE_CANDIDATE_DRIFT")
    before["services"]["coordinator"]["image"] = expected[1]
    need(get_paths() == paths and render(paths) == before,
         "CLASSIFIER_CORE_COMPOSE_ORIGINAL_DRIFT")


def prepare_classifier_coordinator_pin_witness(stage, expected, candidate_image,
                                               old_sha, new_sha):
    """Inactive preflight only: stage exact old/new Compose pins, never activate.

    The native coordinator is Compose-managed (unlike the two B2B workers).
    Preserve the existing immutable pin format and compare the entire rendered
    configuration in memory. A successful witness is not a cutover gate.
    The caller must hold the existing host activation lock when integrating
    this helper into a future joint snapshot and switch.
    """
    stage = Path(stage)
    need(stage.is_dir() and not stage.is_symlink()
         and stage.stat().st_uid == os.geteuid()
         and stage.stat().st_mode & 0o077 == 0
         and isinstance(expected, tuple) and len(expected) == 2
         and re.fullmatch(r"[a-f0-9]{64}", expected[0])
         and all(re.fullmatch(r"sha256:[a-f0-9]{64}", v)
                 for v in (expected[1], candidate_image))
         and expected[1] != candidate_image
         and all(re.fullmatch(r"[a-f0-9]{64}", v) for v in (old_sha, new_sha))
         and old_sha != new_sha, "CLASSIFIER_CORE_PIN_INPUT_INVALID")
    get_paths, render, pin = _classifier_coordinator_compose_context(expected)

    def pin_bytes(image):
        return ('services:\n  coordinator:\n    image: "' + image
                + '"\n    pull_policy: never\n').encode("ascii")

    def stage_pin(path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    old_data, next_data = pin_bytes(expected[1]), pin_bytes(candidate_image)
    original, trial_pin = stage / "coordinator-pin-original.yml", stage / "coordinator-pin-candidate.yml"
    need(not original.exists() and not original.is_symlink()
         and not trial_pin.exists() and not trial_pin.is_symlink(),
         "CLASSIFIER_CORE_PIN_STAGE_EXISTS")
    need(pin.read_bytes() == old_data, "CLASSIFIER_CORE_PIN_FORMAT_DRIFT")
    _verify_classifier_originals({CORE: expected}, old_sha, {CORE: "coordinator"})
    need(classifier_image_id(candidate_image) == candidate_image
         and classifier_image_hash(candidate_image) == new_sha,
         "CLASSIFIER_CORE_PIN_CANDIDATE_DRIFT")
    paths = get_paths()
    before = render(paths)
    need(before["services"]["coordinator"].get("image") == expected[1]
         and before["services"]["coordinator"].get("pull_policy") == "never",
         "CLASSIFIER_CORE_PIN_OLD_IMAGE_DRIFT")
    stage_pin(trial_pin, next_data)
    # Replace the pin in its original precedence position, not at the end.
    trial = render([trial_pin if p == pin else p for p in paths])
    before["services"]["coordinator"]["image"] = candidate_image
    need(trial == before, "CLASSIFIER_CORE_PIN_NON_IMAGE_DRIFT")
    before["services"]["coordinator"]["image"] = expected[1]
    need(get_paths() == paths and pin.read_bytes() == old_data
         and render(paths) == before,
         "CLASSIFIER_CORE_PIN_ORIGINAL_DRIFT")
    _verify_classifier_originals({CORE: expected}, old_sha, {CORE: "coordinator"})
    need(classifier_image_id(candidate_image) == candidate_image
         and classifier_image_hash(candidate_image) == new_sha,
         "CLASSIFIER_CORE_PIN_CANDIDATE_DRIFT")
    stage_pin(original, old_data)
    stage_pin(stage / "coordinator-compose-original.sha256",
              _classifier_compose_witness_digest(paths, before))
    fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    # Only non-secret immutable identifiers; never serialize rendered config.
    return {"schema": 1, "original_id": expected[0],
            "original_image": expected[1], "candidate_image": candidate_image,
            "original_pin_sha256": hashlib.sha256(old_data).hexdigest(),
            "candidate_pin_sha256": hashlib.sha256(next_data).hexdigest()}



def transition_classifier_coordinator_pin(stage, witness, *, target, coordinator_stopped=False):
    """Inactive exact-byte pin promotion/rollback primitive.

    Caller must hold the existing host activation lock and verify the full
    schema-2 snapshot, Compose layout and all release gates first. This helper
    never starts/recreates a container and is not an authorization to deploy.
    A failed or uncertain return must be reconciled by inspecting the live pin;
    never blindly repeat a transition. A future joint switch may explicitly
    require the exact original coordinator to be exited before promotion or
    pre-start rollback. The latter is not valid after replacing the original
    container. Neither is proof of watchdog fencing, a separate gate.
    """
    import stat
    import tempfile

    need(target in ("candidate", "original")
         and type(coordinator_stopped) is bool
         and isinstance(witness, dict)
         and set(witness) == {
             "schema", "original_id", "original_image", "candidate_image",
             "original_pin_sha256", "candidate_pin_sha256"
         } and witness.get("schema") == 1
         and all(isinstance(witness[k], str) for k in witness if k != "schema")
         and re.fullmatch(r"[a-f0-9]{64}", witness["original_id"])
         and witness["original_image"] != witness["candidate_image"]
         and all(re.fullmatch(r"sha256:[a-f0-9]{64}", witness[k + "_image"])
                 and re.fullmatch(r"[a-f0-9]{64}", witness[k + "_pin_sha256"])
                 for k in ("original", "candidate")),
         "CLASSIFIER_CORE_PIN_TRANSITION_INVALID")
    stage = Path(stage)
    root = Path.home() / "serviceit"
    folder = root / "config"
    live = folder / "native-five-minute-core-image.compose.yml"
    for directory in (root, folder, stage):
        need(directory.is_dir() and not directory.is_symlink()
             and directory.stat().st_uid == os.geteuid()
             and directory.stat().st_mode & 0o022 == 0,
             "CLASSIFIER_CORE_PIN_TRANSITION_DIRECTORY_UNTRUSTED")
    need(stage.stat().st_mode & 0o077 == 0,
         "CLASSIFIER_CORE_PIN_TRANSITION_DIRECTORY_UNTRUSTED")
    data = {}
    for kind in ("original", "candidate"):
        data[kind] = ('services:\n  coordinator:\n    image: "'
                      + witness[kind + "_image"]
                      + '"\n    pull_policy: never\n').encode("ascii")
        need(hashlib.sha256(data[kind]).hexdigest()
             == witness[kind + "_pin_sha256"],
             "CLASSIFIER_CORE_PIN_TRANSITION_DIGEST_DRIFT")

    def read_exact(path, kind):
        need(path.is_file() and not path.is_symlink(),
             "CLASSIFIER_CORE_PIN_TRANSITION_FILE_UNTRUSTED")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            need(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid()
                 and meta.st_mode & 0o077 == 0 and meta.st_nlink == 1
                 and meta.st_size == len(data[kind]),
                 "CLASSIFIER_CORE_PIN_TRANSITION_FILE_UNTRUSTED")
            need(stream.read(len(data[kind]) + 1) == data[kind],
                 "CLASSIFIER_CORE_PIN_TRANSITION_BYTES_DRIFT")

    former = "original" if target == "candidate" else "candidate"
    tmp = None
    try:
        for kind in ("original", "candidate"):
            read_exact(stage / ("coordinator-pin-" + kind + ".yml"), kind)
        read_exact(live, former)
        # Same-directory temporary file ensures atomic replacement. Keep
        # staged pins immutable for rollback, including on an uncertain error.
        fd, tmp_name = tempfile.mkstemp(prefix=".b2b-pin-", dir=folder)
        tmp = Path(tmp_name)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data[target])
            stream.flush()
            os.fsync(stream.fileno())
        read_exact(tmp, target)
        if target == "candidate":
            _attest_classifier_coordinator_compose_for_promotion(
                stage, witness, running=not coordinator_stopped)
        elif coordinator_stopped:
            _attest_classifier_coordinator_compose_for_promotion(
                stage, witness, running=False, rollback=True)
        for kind in ("original", "candidate"):
            read_exact(stage / ("coordinator-pin-" + kind + ".yml"), kind)
        read_exact(live, former)
        os.replace(tmp, live)
        tmp = None
        dirfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        read_exact(live, target)
    except OSError:
        raise Blocked("CLASSIFIER_CORE_PIN_TRANSITION_IO_UNCERTAIN") from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return witness[target + "_image"]


def reconcile_classifier_coordinator_pin(stage, witness):
    """Read-only pin reconciliation after an uncertain transition.

    Return only "original" or "candidate" for a byte-exact, trusted live pin.
    Any unknown or inaccessible state blocks automatic recovery. The caller
    must hold the shared activation lock and independently reconcile container
    and Compose state before deciding on a rollback. Never retry a write here.
    """
    import stat

    need(isinstance(witness, dict)
         and set(witness) == {
             "schema", "original_id", "original_image", "candidate_image",
             "original_pin_sha256", "candidate_pin_sha256"
         } and type(witness["schema"]) is int and witness["schema"] == 1
         and all(isinstance(witness[k], str) for k in witness if k != "schema")
         and re.fullmatch(r"[a-f0-9]{64}", witness["original_id"])
         and witness["original_image"] != witness["candidate_image"]
         and all(re.fullmatch(r"sha256:[a-f0-9]{64}", witness[k + "_image"])
                 and re.fullmatch(r"[a-f0-9]{64}", witness[k + "_pin_sha256"])
                 for k in ("original", "candidate")),
         "CLASSIFIER_CORE_PIN_RECONCILE_WITNESS_INVALID")
    stage = Path(stage)
    root = Path.home() / "serviceit"
    folder = root / "config"
    live = folder / "native-five-minute-core-image.compose.yml"
    data = {}
    for kind in ("original", "candidate"):
        data[kind] = ('services:\n  coordinator:\n    image: "'
                      + witness[kind + "_image"]
                      + '"\n    pull_policy: never\n').encode("ascii")
        need(hashlib.sha256(data[kind]).hexdigest()
             == witness[kind + "_pin_sha256"],
             "CLASSIFIER_CORE_PIN_RECONCILE_DIGEST_DRIFT")

    def read_private(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            need(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid()
                 and meta.st_mode & 0o077 == 0 and meta.st_nlink == 1
                 and meta.st_size == len(data["original"]),
                 "CLASSIFIER_CORE_PIN_RECONCILE_FILE_UNTRUSTED")
            value = stream.read(len(data["original"]) + 1)
            current = os.stat(path, follow_symlinks=False)
            need((current.st_dev, current.st_ino, current.st_size,
                  current.st_mtime_ns, current.st_ctime_ns)
                 == (meta.st_dev, meta.st_ino, meta.st_size,
                     meta.st_mtime_ns, meta.st_ctime_ns),
                 "CLASSIFIER_CORE_PIN_RECONCILE_FILE_DRIFT")
            return value

    try:
        for directory in (root, folder, stage):
            need(directory.is_dir() and not directory.is_symlink()
                 and directory.stat().st_uid == os.geteuid()
                 and directory.stat().st_mode & 0o022 == 0,
                 "CLASSIFIER_CORE_PIN_RECONCILE_DIRECTORY_UNTRUSTED")
        need(stage.stat().st_mode & 0o077 == 0,
             "CLASSIFIER_CORE_PIN_RECONCILE_DIRECTORY_UNTRUSTED")
        for kind in ("original", "candidate"):
            need(read_private(stage / ("coordinator-pin-" + kind + ".yml"))
                 == data[kind], "CLASSIFIER_CORE_PIN_RECONCILE_STAGED_DRIFT")
        value = read_private(live)
        matches = [kind for kind in data if value == data[kind]]
        need(len(matches) == 1, "CLASSIFIER_CORE_PIN_RECONCILE_UNKNOWN")
        for kind in ("original", "candidate"):
            need(read_private(stage / ("coordinator-pin-" + kind + ".yml"))
                 == data[kind], "CLASSIFIER_CORE_PIN_RECONCILE_STAGED_DRIFT")
        need(read_private(live) == value, "CLASSIFIER_CORE_PIN_RECONCILE_FILE_DRIFT")
        return matches[0]
    except OSError:
        raise Blocked("CLASSIFIER_CORE_PIN_RECONCILE_IO_UNCERTAIN") from None


def attest_classifier_started_coordinator(stage, witness, candidate_id, new_sha):
    """Inactive read-only post-start gate, not a cutover or rollback operation.

    The caller must bind candidate_id to a separately verified creation result,
    hold the shared lock and independently fence other lifecycle operations.
    Never infer a successful creation from a name or retry an uncertain create.
    """
    need(isinstance(candidate_id, str) and re.fullmatch(r"[a-f0-9]{64}", candidate_id)
         and isinstance(new_sha, str) and re.fullmatch(r"[a-f0-9]{64}", new_sha),
         "CLASSIFIER_CORE_STARTED_INPUT_INVALID")
    need(reconcile_classifier_coordinator_pin(stage, witness) == "candidate",
         "CLASSIFIER_CORE_STARTED_PIN_NOT_CANDIDATE")
    need(candidate_id != witness["original_id"],
         "CLASSIFIER_CORE_STARTED_ORIGINAL_ID")
    image = witness["candidate_image"]

    def running_source():
        doc = inspect(CORE)
        state = doc.get("State", {})
        need(doc.get("Id") == candidate_id and doc.get("Image") == image
             and state.get("Status") == "running"
             and state.get("Running") is True
             and all(state.get(key) is False for key in ("Restarting", "Paused", "Dead")),
             "CLASSIFIER_CORE_STARTED_IDENTITY_DRIFT")
        need(classifier_image_id(image) == image and classifier_image_hash(image) == new_sha,
             "CLASSIFIER_CORE_STARTED_IMAGE_DRIFT")
        actual = run(["docker", "exec", candidate_id, "python", "-B", "-c",
                      CLASSIFIER_HASH_CODE], timeout=60).stdout.strip()
        need(actual == new_sha, "CLASSIFIER_CORE_STARTED_SOURCE_DRIFT")

    running_source()
    _attest_classifier_coordinator_compose_for_promotion(
        stage, witness, active_candidate_id=candidate_id)
    need(reconcile_classifier_coordinator_pin(stage, witness) == "candidate",
         "CLASSIFIER_CORE_STARTED_PIN_NOT_CANDIDATE")
    running_source()
    return candidate_id


def attest_classifier_snapshot_coordinator(stage, witness, old_sha, new_sha):
    """Read-only revalidation of the immutable Compose pin witness.

    Never render or persist secret-bearing Compose data here. This helper
    does not install a pin, start a service, or authorize a release.
    """
    need(isinstance(witness, dict) and set(witness) == {
        "schema", "original_id", "original_image", "candidate_image",
        "original_pin_sha256", "candidate_pin_sha256"
    } and witness.get("schema") == 1
        and all(isinstance(witness[k], str) for k in witness if k != "schema")
        and re.fullmatch(r"[a-f0-9]{64}", witness["original_id"])
        and all(re.fullmatch(r"sha256:[a-f0-9]{64}", witness[k])
                for k in ("original_image", "candidate_image"))
        and witness["original_image"] != witness["candidate_image"]
        and all(re.fullmatch(r"[a-f0-9]{64}", witness[k])
                for k in ("original_pin_sha256", "candidate_pin_sha256")),
        "CLASSIFIER_SNAPSHOT_CORE_WITNESS_INVALID")
    stage = Path(stage)
    live_pin = Path.home() / "serviceit/config/native-five-minute-core-image.compose.yml"
    for path, key, image_key in (
        (stage / "coordinator-pin-original.yml", "original_pin_sha256", "original_image"),
        (stage / "coordinator-pin-candidate.yml", "candidate_pin_sha256", "candidate_image"),
        (live_pin, "original_pin_sha256", "original_image"),
    ):
        expected_bytes = ('services:\n  coordinator:\n    image: "'
                          + witness[image_key]
                          + '"\n    pull_policy: never\n').encode("ascii")
        need(path.is_file() and not path.is_symlink()
             and path.stat().st_uid == os.geteuid()
             and path.stat().st_mode & 0o077 == 0
             and path.stat().st_size == len(expected_bytes)
             and path.read_bytes() == expected_bytes
             and hashlib.sha256(expected_bytes).hexdigest() == witness[key],
             "CLASSIFIER_SNAPSHOT_CORE_PIN_DRIFT")
    original = (witness["original_id"], witness["original_image"])
    _verify_classifier_originals({CORE: original}, old_sha, {CORE: "coordinator"})
    need(classifier_image_id(witness["candidate_image"]) == witness["candidate_image"]
         and classifier_image_hash(witness["candidate_image"]) == new_sha,
         "CLASSIFIER_SNAPSHOT_CORE_IMAGE_DRIFT")


def snapshot_classifier_release(stage, run_id, expected, images, containers,
                                old_sha, new_sha, backup_sha, *, coordinator_witness=None):
    """Create a fresh local PG archive and durable, secret-free rollback witness.

    Only the independently reviewed, staged backup utility may run. No restore,
    trimming, stopping, starting, renaming or deleting containers occurs here.
    The returned manifest is a pre-cutover witness, not authorization to deploy.
    """
    import types
    stage = Path(stage)
    need(re.fullmatch(r"[0-9]{7,16}", run_id) is not None
         and all(re.fullmatch(r"[a-f0-9]{64}", x) for x in
                 (old_sha, new_sha, backup_sha))
         and old_sha != new_sha
         and set(expected) == set(images) == set(containers) == set(CLASSIFIER_ROLES)
         and stage.is_dir() and not stage.is_symlink()
         and stage.stat().st_uid == os.geteuid()
         and stage.stat().st_mode & 0o077 == 0,
         "CLASSIFIER_SNAPSHOT_INPUT_INVALID")
    manifest = stage / ("rollback-" + run_id + ".json")
    need(not manifest.exists() and not manifest.is_symlink(),
         "CLASSIFIER_SNAPSHOT_ALREADY_EXISTS")
    utility = stage / "serviceit_vps_pg_backup.py"
    need(utility.is_file() and not utility.is_symlink()
         and utility.stat().st_uid == os.geteuid()
         and utility.stat().st_mode & 0o077 == 0
         and 0 < utility.stat().st_size <= 100000,
         "CLASSIFIER_BACKUP_UTILITY_UNTRUSTED")
    data = utility.read_bytes()
    need(hashlib.sha256(data).hexdigest() == backup_sha,
         "CLASSIFIER_BACKUP_UTILITY_DRIFT")
    core = inspect(CORE)
    core_id = core.get("Id")
    need(isinstance(core_id, str) and re.fullmatch(r"[a-f0-9]{64}", core_id)
         and core.get("State", {}).get("Running") is True,
         "CLASSIFIER_SNAPSHOT_CORE_UNHEALTHY")

    # Optional schema 2 is deliberately incompatible with the existing
    # two-service switch. It records a joint rollback witness, not permission
    # to activate a coordinator pin.
    if coordinator_witness is not None:
        need(isinstance(coordinator_witness, dict),
             "CLASSIFIER_SNAPSHOT_CORE_WITNESS_INVALID")
        coordinator_witness = dict(coordinator_witness)

    def attest():
        if coordinator_witness is not None:
            attest_classifier_snapshot_coordinator(
                stage, coordinator_witness, old_sha, new_sha)
            need(coordinator_witness["original_id"] == core_id,
                 "CLASSIFIER_SNAPSHOT_CORE_WITNESS_ID_DRIFT")
            _attest_classifier_coordinator_compose_for_promotion(
                stage, coordinator_witness)
        verify_classifier_originals(expected, old_sha)
        for name in CLASSIFIER_ROLES:
            verify_classifier_container_candidate(
                name, *expected[name], containers[name], images[name])
            need(classifier_image_hash(images[name]) == new_sha,
                 "CLASSIFIER_SNAPSHOT_CANDIDATE_DRIFT")
        classifier_queue_preflight(*expected[WRITER])
        current = inspect(CORE)
        need(current.get("Id") == core_id
             and current.get("State", {}).get("Running") is True,
             "CLASSIFIER_SNAPSHOT_CORE_DRIFT")

    attest()
    # Execute the verified bytes, not a second read of a mutable path.
    module = types.ModuleType("guarded_pg_backup")
    module.__file__ = str(utility)
    exec(compile(data, str(utility), "exec"), module.__dict__)
    with module.exclusive_backup_lock():
        archive = module.create_backup()
        need(isinstance(archive, Path) and archive.parent == module.BACKUPS
             and module.BACKUP_FILE_RE.fullmatch(archive.name) is not None,
             "CLASSIFIER_SNAPSHOT_ARCHIVE_PATH_INVALID")
        module.validate_dump(archive)
        digest = hashlib.sha256()
        with archive.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        attest()
        witness = {
            "schema": 1, "run_id": run_id,
            "created_utc_epoch": int(time.time()),
            "old_classifier_sha256": old_sha, "new_classifier_sha256": new_sha,
            "backup_utility_sha256": backup_sha, "coordinator_id": core_id,
            "pg_archive": archive.name, "pg_archive_sha256": digest.hexdigest(),
            "services": {
                name: {"original_id": expected[name][0],
                       "original_image": expected[name][1],
                       "rollback_name": name.removesuffix("-1") + "-rollback-" + run_id,
                       "candidate_id": containers[name],
                       "candidate_image": images[name]}
                for name in CLASSIFIER_ROLES
            },
        }
        if coordinator_witness is not None:
            witness["schema"] = 2
            witness["coordinator_pin"] = coordinator_witness
        descriptor = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(witness, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        directory = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return manifest



def prepare_guarded_classifier_three_service_release(
        stage, run_id, expected, old_sha, new_sha, backup_sha):
    """Inactive joint preparation: build, stage, attest and snapshot all roles.

    Caller must hold the existing activation lock and pass independent
    exact-head/audit gates. No live pin replacement, container start/stop,
    or CRM write is permitted here. The schema-2 manifest is deliberately
    incompatible with the existing two-worker switch.
    """
    roles = {**CLASSIFIER_ROLES, CORE: "coordinator"}
    need(set(expected) == set(roles), "CLASSIFIER_JOINT_PREP_ROLES_INVALID")
    _verify_classifier_originals(expected, old_sha, roles)
    classifier_queue_preflight(*expected[WRITER])
    images = prepare_classifier_three_service_candidates(
        stage, run_id, expected, old_sha, new_sha)
    need(set(images) == set(roles), "CLASSIFIER_JOINT_PREP_IMAGES_INVALID")
    candidate_source_probe(*expected[WRITER], images[WRITER])
    pin = prepare_classifier_coordinator_pin_witness(
        stage, expected[CORE], images[CORE], old_sha, new_sha)
    workers = {name: expected[name] for name in CLASSIFIER_ROLES}
    worker_images = {name: images[name] for name in CLASSIFIER_ROLES}
    containers = {
        name: create_classifier_container_candidate(
            name, run_id, *workers[name], worker_images[name])
        for name in (RECEIVER, WRITER)
    }
    need(len({*(value[0] for value in expected.values()),
              *containers.values()}) == 5,
         "CLASSIFIER_JOINT_PREP_DUPLICATE_ID")
    # The snapshot repeats the exact worker, queue and whole Compose gates
    # before and after the archive, and persists the schema-2 witness.
    manifest = snapshot_classifier_release(
        stage, run_id, workers, worker_images, containers,
        old_sha, new_sha, backup_sha, coordinator_witness=pin)
    return images, containers, manifest


def _load_classifier_switch_witness(stage, run_id, expected, images, containers,
                                    old_sha, new_sha, backup_sha, *, schema):
    """Common read-only archive and exact worker identity gate; no activation."""
    need(schema in (1, 2), "CLASSIFIER_SWITCH_SCHEMA_INVALID")
    stage = Path(stage)
    need(re.fullmatch(r"[0-9]{7,16}", run_id) is not None
         and set(expected) == set(images) == set(containers) == set(CLASSIFIER_ROLES)
         and all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in
                 (old_sha, new_sha, backup_sha))
         and old_sha != new_sha,
         "CLASSIFIER_SWITCH_INPUT_INVALID")
    ids = [expected[name][0] for name in CLASSIFIER_ROLES] + list(containers.values())
    need(len(set(ids)) == 4 and all(re.fullmatch(r"[a-f0-9]{64}", i) for i in ids)
         and all(re.fullmatch(r"sha256:[a-f0-9]{64}", expected[name][1])
                 and re.fullmatch(r"sha256:[a-f0-9]{64}", images[name])
                 and expected[name][1] != images[name] for name in CLASSIFIER_ROLES),
         "CLASSIFIER_SWITCH_ID_INVALID")
    backup_names = {name: name.removesuffix("-1") + "-rollback-" + run_id
                    for name in CLASSIFIER_ROLES}
    candidate_names = {name: name.removesuffix("-1") + "-classifier-candidate-" + run_id
                       for name in CLASSIFIER_ROLES}
    manifest = stage / ("rollback-" + run_id + ".json")
    need(stage.is_dir() and not stage.is_symlink()
         and stage.stat().st_uid == os.geteuid() and stage.stat().st_mode & 0o077 == 0
         and manifest.is_file() and not manifest.is_symlink()
         and manifest.stat().st_uid == os.geteuid()
         and manifest.stat().st_mode & 0o077 == 0
         and 0 < manifest.stat().st_size <= 20000,
         "CLASSIFIER_SWITCH_MANIFEST_UNTRUSTED")
    def unique_keys(pairs):
        values = {}
        for key, value in pairs:
            need(key not in values, "CLASSIFIER_SWITCH_MANIFEST_DUPLICATE_KEY")
            values[key] = value
        return values

    witness = json.loads(manifest.read_text(encoding="utf-8"),
                         object_pairs_hook=unique_keys)
    need(isinstance(witness, dict)
         and type(witness.get("schema")) is int
         and witness["schema"] == schema and witness.get("run_id") == run_id
         and witness.get("old_classifier_sha256") == old_sha
         and witness.get("new_classifier_sha256") == new_sha
         and witness.get("backup_utility_sha256") == backup_sha
         and type(witness.get("created_utc_epoch")) is int
         and 0 <= time.time() - witness["created_utc_epoch"] <= 900
         and witness.get("services") == {
             name: {"original_id": expected[name][0], "original_image": expected[name][1],
                    "rollback_name": backup_names[name], "candidate_id": containers[name],
                    "candidate_image": images[name]} for name in CLASSIFIER_ROLES},
         "CLASSIFIER_SWITCH_MANIFEST_DRIFT")
    archive_name, archive_sha = witness.get("pg_archive"), witness.get("pg_archive_sha256")
    need(isinstance(archive_name, str)
         and re.fullmatch(r"svc-it-leadgen-\d{8}T\d{6}Z-[a-f0-9]{8}\.dump", archive_name)
         and isinstance(archive_sha, str) and re.fullmatch(r"[a-f0-9]{64}", archive_sha),
         "CLASSIFIER_SWITCH_ARCHIVE_WITNESS_INVALID")
    folder = Path.home() / "serviceit" / "backups"
    archive = folder / archive_name
    need(folder.is_dir() and not folder.is_symlink()
         and folder.stat().st_uid == os.geteuid() and folder.stat().st_mode & 0o077 == 0
         and archive.is_file() and not archive.is_symlink()
         and archive.stat().st_uid == os.geteuid() and archive.stat().st_mode & 0o077 == 0
         and 5 <= archive.stat().st_size <= 1024 * 1024 * 1024,
         "CLASSIFIER_SWITCH_ARCHIVE_UNTRUSTED")
    digest = hashlib.sha256()
    with archive.open("rb") as handle:
        need(handle.read(5) == b"PGDMP", "CLASSIFIER_SWITCH_ARCHIVE_MAGIC")
        handle.seek(0)
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    need(digest.hexdigest() == archive_sha, "CLASSIFIER_SWITCH_ARCHIVE_DRIFT")
    core_id = witness.get("coordinator_id")
    need(isinstance(core_id, str) and re.fullmatch(r"[a-f0-9]{64}", core_id),
         "CLASSIFIER_SWITCH_CORE_INVALID")

    need(core_id not in ids, "CLASSIFIER_SWITCH_CORE_ID_COLLISION")
    if schema == 2:
        pin = witness.get("coordinator_pin")
        need(isinstance(pin, dict) and pin.get("original_id") == core_id,
             "CLASSIFIER_SWITCH_CORE_WITNESS_DRIFT")
    else:
        need("coordinator_pin" not in witness, "CLASSIFIER_SWITCH_UNEXPECTED_CORE_PIN")
    return witness, backup_names, candidate_names


def attest_guarded_classifier_three_service_switch(
        stage, run_id, expected, images, containers, old_sha, new_sha, backup_sha):
    """Revalidate a joint schema-2 snapshot immediately before a future switch.

    No pin write, container lifecycle operation or CRM/PG mutation is allowed.
    The existing two-service switch and live entrypoint remain unchanged in
    scope. The caller must still hold the shared lock and independently fence
    the coordinator, watchdog and workers before any lifecycle operation.
    """
    roles = {**CLASSIFIER_ROLES, CORE: "coordinator"}
    need(set(expected) == set(images) == set(roles)
         and set(containers) == set(CLASSIFIER_ROLES),
         "CLASSIFIER_JOINT_SWITCH_ROLES_INVALID")
    workers = {name: expected[name] for name in CLASSIFIER_ROLES}
    worker_images = {name: images[name] for name in CLASSIFIER_ROLES}
    witness, _, _ = _load_classifier_switch_witness(
        stage, run_id, workers, worker_images, containers,
        old_sha, new_sha, backup_sha, schema=2)
    pin = witness["coordinator_pin"]
    need(isinstance(expected[CORE], tuple) and len(expected[CORE]) == 2
         and (pin.get("original_id"), pin.get("original_image")) == expected[CORE]
         and pin.get("candidate_image") == images[CORE],
         "CLASSIFIER_JOINT_SWITCH_CORE_BINDING_DRIFT")
    attest_classifier_snapshot_coordinator(stage, pin, old_sha, new_sha)
    _attest_classifier_coordinator_compose_for_promotion(stage, pin)
    verify_classifier_originals(workers, old_sha)
    for name in CLASSIFIER_ROLES:
        verify_classifier_container_candidate(
            name, *workers[name], containers[name], worker_images[name])
        need(classifier_image_hash(worker_images[name]) == new_sha,
             "CLASSIFIER_JOINT_SWITCH_WORKER_SOURCE_DRIFT")
    classifier_queue_preflight(*workers[WRITER])
    # Recheck the immutable pin and original whole-Compose render after the
    # worker/queue probes; this is still only a read-only pre-switch witness.
    attest_classifier_snapshot_coordinator(stage, pin, old_sha, new_sha)
    _attest_classifier_coordinator_compose_for_promotion(stage, pin)
    return witness


def switch_guarded_classifier_release(stage, run_id, expected, images, containers,
                                      old_sha, new_sha, backup_sha):
    """Promote only prepared exact-ID containers; preserve all rollback evidence.

    The caller must have independently verified the existing release gate,
    watchdog/concurrency fencing, and exact-head CI. This function is not yet
    called by main() or the deployed workflow. Never replay B2B or restore PG.
    """
    witness, backup_names, candidate_names = _load_classifier_switch_witness(
        stage, run_id, expected, images, containers,
        old_sha, new_sha, backup_sha, schema=1)
    core_id = witness["coordinator_id"]

    def core_ok():
        doc = inspect(CORE)
        need(doc.get("Id") == core_id and doc.get("State", {}).get("Running") is True,
             "CLASSIFIER_SWITCH_CORE_DRIFT")

    def layout():
        # Require a successful full inventory; failed inspect is not proof of
        # an absent name. Never act on a container not in the exact witness.
        output = run(["docker", "ps", "-a", "--no-trunc", "--format",
                      "{{.ID}} {{.Names}}"]).stdout
        names = {}
        for line in output.splitlines():
            fields = line.split()
            need(len(fields) == 2 and re.fullmatch(r"[a-f0-9]{64}", fields[0])
                 and fields[1] not in names, "CLASSIFIER_SWITCH_INVENTORY_INVALID")
            names[fields[1]] = fields[0]
        result = {}
        for name in CLASSIFIER_ROLES:
            old_id, old_image = expected[name]
            new_id = containers[name]
            old, new = inspect(old_id), inspect(new_id)
            for doc, ident, image in ((old, old_id, old_image),
                                      (new, new_id, images[name])):
                state = doc.get("State", {})
                need(doc.get("Id") == ident and doc.get("Image") == image
                     and type(state.get("Running")) is bool
                     and state.get("Restarting") is False
                     and isinstance(doc.get("Name"), str) and doc["Name"].startswith("/"),
                     "CLASSIFIER_SWITCH_CONTAINER_DRIFT")
            old_name, new_name = old["Name"][1:], new["Name"][1:]
            need(old_name in (name, backup_names[name])
                 and new_name in (name, candidate_names[name])
                 and old_name != new_name
                 and not (old["State"]["Running"] and new["State"]["Running"]),
                 "CLASSIFIER_SWITCH_LAYOUT_DRIFT")
            owners = {old_name: old_id, new_name: new_id}
            for reserved in (name, backup_names[name], candidate_names[name]):
                need(names.get(reserved) == owners.get(reserved),
                     "CLASSIFIER_SWITCH_UNKNOWN_CONTAINER")
            result[name] = (old, new)
        return result

    def stopped(doc):
        return doc["State"]["Running"] is False

    def rollback_exact():
        try:
            layout()
            # Quiesce candidates before restoring either original. Keep both
            # candidates and originals, even after an uncertain rename result.
            for name in (RECEIVER, WRITER):
                _, new = layout()[name]
                if not stopped(new):
                    run(["docker", "stop", "--time", "20", containers[name]], timeout=40)
                    need(stopped(layout()[name][1]), "CLASSIFIER_ROLLBACK_STOP_UNVERIFIED")
            for name in (WRITER, RECEIVER):
                _, new = layout()[name]
                if new["Name"] == "/" + name:
                    run(["docker", "rename", containers[name], candidate_names[name]])
                    need(layout()[name][1]["Name"] == "/" + candidate_names[name],
                         "CLASSIFIER_ROLLBACK_CANDIDATE_NAME")
            for name in (RECEIVER, WRITER):
                old, _ = layout()[name]
                if old["Name"] == "/" + backup_names[name]:
                    run(["docker", "rename", expected[name][0], name])
                    need(layout()[name][0]["Name"] == "/" + name,
                         "CLASSIFIER_ROLLBACK_ORIGINAL_NAME")
                old, _ = layout()[name]
                if stopped(old):
                    run(["docker", "start", expected[name][0]], timeout=40)
                    need(not stopped(layout()[name][0]), "CLASSIFIER_ROLLBACK_START_UNVERIFIED")
            check_receiver()
            time.sleep(2)
            return all(old["Name"] == "/" + name and not stopped(old)
                       and new["Name"] == "/" + candidate_names[name] and stopped(new)
                       for name, (old, new) in layout().items())
        except Exception:
            return False

    core_ok()
    verify_classifier_originals(expected, old_sha)
    for name in CLASSIFIER_ROLES:
        verify_classifier_container_candidate(name, *expected[name],
                                              containers[name], images[name])
        need(classifier_image_hash(images[name]) == new_sha,
             "CLASSIFIER_SWITCH_CANDIDATE_SOURCE_DRIFT")
    initial = layout()
    need(all(old["Name"] == "/" + name and not stopped(old)
             and new["Name"] == "/" + candidate_names[name] and stopped(new)
             for name, (old, new) in initial.items()),
         "CLASSIFIER_SWITCH_INITIAL_LAYOUT")
    classifier_queue_preflight(*expected[WRITER])
    core_ok()
    try:
        # Fence incoming requests first. A queue sample while receiver is
        # running cannot establish that the switch window is empty.
        for name in (RECEIVER, WRITER):
            old, new = layout()[name]
            need(old["Name"] == "/" + name and not stopped(old) and stopped(new),
                 "CLASSIFIER_SWITCH_PRESTOP_DRIFT")
            run(["docker", "stop", "--time", "20", expected[name][0]], timeout=40)
            need(stopped(layout()[name][0]), "CLASSIFIER_SWITCH_STOP_UNVERIFIED")
            if name == RECEIVER:
                classifier_queue_preflight(*expected[WRITER])
        need(all(stopped(old) and stopped(new) for old, new in layout().values()),
             "CLASSIFIER_SWITCH_NOT_QUIESCENT")
        classifier_queue_preflight(*expected[WRITER], running=False)
        core_ok()
        for name in (RECEIVER, WRITER):
            run(["docker", "rename", expected[name][0], backup_names[name]])
            need(layout()[name][0]["Name"] == "/" + backup_names[name],
                 "CLASSIFIER_SWITCH_BACKUP_RENAME_UNVERIFIED")
            run(["docker", "rename", containers[name], name])
            need(layout()[name][1]["Name"] == "/" + name,
                 "CLASSIFIER_SWITCH_CANDIDATE_RENAME_UNVERIFIED")
        classifier_queue_preflight(*expected[WRITER], running=False)
        core_ok()
        for name in (RECEIVER, WRITER):
            old, new = layout()[name]
            need(stopped(old) and stopped(new) and new["Name"] == "/" + name,
                 "CLASSIFIER_SWITCH_PRESTART_DRIFT")
            run(["docker", "start", containers[name]], timeout=40)
            need(not stopped(layout()[name][1]), "CLASSIFIER_SWITCH_START_UNVERIFIED")
            actual = run(["docker", "exec", containers[name], "python", "-B", "-c",
                          CLASSIFIER_HASH_CODE], timeout=60).stdout.strip()
            need(actual == new_sha, "CLASSIFIER_SWITCH_RUNNING_SOURCE_DRIFT")
            if name == RECEIVER:
                check_receiver()
        time.sleep(5)
        core_ok()
        need(all(old["Name"] == "/" + backup_names[name] and stopped(old)
                 and new["Name"] == "/" + name and not stopped(new)
                 for name, (old, new) in layout().items()),
             "CLASSIFIER_SWITCH_FINAL_LAYOUT")
        print("B2BLIVE_NEW_CONTAINERS=YES", flush=True)
        print("B2BLIVE_BACKUP_CONTAINERS_PRESERVED=YES", flush=True)
        print("B2BLIVE_ROLLBACK=NOT_NEEDED", flush=True)
        return 0
    except Exception:
        good = rollback_exact()
        print("B2BLIVE_NEW_CONTAINERS=NO", flush=True)
        print("B2BLIVE_ROLLBACK=" + ("YES" if good else "FAILED"), flush=True)
        return 2



def classifier_release_entrypoint(run_id):
    """Fence this release against the existing VPS activation lock.

    V37/coordinator and Writer Witness use this same file and flock protocol.
    Require the existing private regular file: never create, truncate, replace,
    chmod or unlink a lock in production. Fail before any Docker/PG operation.
    """
    import fcntl
    import stat

    config = Path.home() / "serviceit" / "config"
    lock_name = ".serviceit-five-minute-activate.lock"
    dir_fd = None
    lock_fd = None
    try:
        try:
            dir_fd = os.open(config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            lock_fd = os.open(lock_name, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
                              | os.O_NONBLOCK, dir_fd=dir_fd)
            info = os.fstat(lock_fd)
            need(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and info.st_mode & 0o077 == 0 and info.st_nlink == 1,
                 "CLASSIFIER_ACTIVATION_LOCK_UNTRUSTED")
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = os.stat(lock_name, dir_fd=dir_fd, follow_symlinks=False)
            need((current.st_dev, current.st_ino) == (info.st_dev, info.st_ino)
                 and current.st_nlink == 1,
                 "CLASSIFIER_ACTIVATION_LOCK_DRIFT")
        except OSError as exc:
            raise Blocked("CLASSIFIER_ACTIVATION_LOCK_UNAVAILABLE") from exc
        return _classifier_release_entrypoint_locked(run_id)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if dir_fd is not None:
            os.close(dir_fd)


def _classifier_release_entrypoint_locked(run_id):
    """Orchestrate the explicitly selected classifier-only guarded release.

    The calling workflow must independently check exact-head CI, the fresh
    sanitized production audit, watchdog/other release fencing, and delivery
    hashes. No existing workflow selects this mode yet. A plan is an input
    binding, not a substitute for those external checks.
    """
    stage = Path.home() / "serviceit" / "staging" / ("b2b-guarded-" + run_id)
    plan_path = stage / "classifier-release.json"
    plan_sha = os.environ.get("SERVICEIT_B2B_RELEASE_PLAN_SHA256", "")
    head_sha = os.environ.get("SERVICEIT_B2B_RELEASE_HEAD_SHA", "")
    need(re.fullmatch(r"[a-f0-9]{64}", plan_sha) is not None
         and re.fullmatch(r"[a-f0-9]{40}", head_sha) is not None,
         "CLASSIFIER_ENTRY_PLAN_BINDING_INVALID")
    need(stage.is_dir() and not stage.is_symlink()
         and stage.stat().st_uid == os.geteuid()
         and stage.stat().st_mode & 0o077 == 0,
         "CLASSIFIER_ENTRY_STAGE_UNTRUSTED")

    def private_bytes(path, maximum, digest):
        need(path.is_file() and not path.is_symlink()
             and path.stat().st_uid == os.geteuid()
             and path.stat().st_mode & 0o077 == 0
             and 0 < path.stat().st_size <= maximum,
             "CLASSIFIER_ENTRY_FILE_UNTRUSTED")
        data = path.read_bytes()
        need(len(data) <= maximum and hashlib.sha256(data).hexdigest() == digest,
             "CLASSIFIER_ENTRY_FILE_DRIFT")
        return data

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            need(key not in result, "CLASSIFIER_ENTRY_DUPLICATE_KEY")
            result[key] = value
        return result

    plan = json.loads(private_bytes(plan_path, 12000, plan_sha),
                      object_pairs_hook=unique_keys)
    need(isinstance(plan, dict)
         and set(plan) == {"schema", "run_id", "head_sha", "audit_epoch",
                           "old_sha", "new_sha", "backup_sha", "coordinator",
                           "services"}
         and type(plan["schema"]) is int and plan["schema"] == 1
         and plan["run_id"] == run_id and plan["head_sha"] == head_sha
         and type(plan["audit_epoch"]) is int
         and 0 <= time.time() - plan["audit_epoch"] <= 900,
         "CLASSIFIER_ENTRY_PLAN_INVALID")
    old_sha, new_sha, backup_sha = (plan[k] for k in ("old_sha", "new_sha", "backup_sha"))
    need(all(isinstance(x, str) and re.fullmatch(r"[a-f0-9]{64}", x)
             for x in (old_sha, new_sha, backup_sha))
         and old_sha != new_sha,
         "CLASSIFIER_ENTRY_DIGEST_INVALID")

    def identity(value):
        need(isinstance(value, dict) and set(value) == {"container", "image"}
             and isinstance(value["container"], str)
             and isinstance(value["image"], str)
             and re.fullmatch(r"[a-f0-9]{64}", value["container"])
             and re.fullmatch(r"sha256:[a-f0-9]{64}", value["image"]),
             "CLASSIFIER_ENTRY_IDENTITY_INVALID")
        return value["container"], value["image"]

    need(isinstance(plan["services"], dict)
         and set(plan["services"]) == set(CLASSIFIER_ROLES),
         "CLASSIFIER_ENTRY_SERVICES_INVALID")
    expected = {name: identity(plan["services"][name]) for name in CLASSIFIER_ROLES}
    core_id, core_image = identity(plan["coordinator"])
    need(len({core_id, *(value[0] for value in expected.values())}) == 3,
         "CLASSIFIER_ENTRY_DUPLICATE_ID")

    def core_ok():
        core = inspect(CORE)
        need(core.get("Id") == core_id and core.get("Image") == core_image
             and core.get("State", {}).get("Running") is True
             and not core.get("State", {}).get("Restarting"),
             "CLASSIFIER_ENTRY_COORDINATOR_DRIFT")
        need(run(["docker", "exec", core_id, "python", "-B", "-c",
                  CLASSIFIER_HASH_CODE], timeout=60).stdout.strip() == old_sha
             and classifier_image_id(core_image) == core_image
             and classifier_image_hash(core_image) == old_sha,
             "CLASSIFIER_ENTRY_COORDINATOR_SOURCE_DRIFT")

    private_bytes(stage / CLASSIFIER, 190000, new_sha)
    private_bytes(stage / "serviceit_vps_pg_backup.py", 100000, backup_sha)
    core_ok()
    verify_classifier_originals(expected, old_sha)
    images, containers = prepare_guarded_classifier_release(
        stage, run_id, expected, old_sha, new_sha)
    core_ok()
    snapshot_classifier_release(stage, run_id, expected, images, containers,
                                old_sha, new_sha, backup_sha)
    core_ok()
    return switch_guarded_classifier_release(
        stage, run_id, expected, images, containers, old_sha, new_sha, backup_sha)


def main():
    ref = os.environ.get("SERVICEIT_B2B_DEPLOY_RUN_ID", "")
    need(re.fullmatch(r"[0-9]{7,16}", ref) is not None, "RUN_ID_INVALID")
    need(os.geteuid() != 0, "NONROOT_REQUIRED")
    mode = os.environ.get("SERVICEIT_B2B_RELEASE_MODE", "")
    if mode or any(key in os.environ for key in
                   ("SERVICEIT_B2B_RELEASE_PLAN_SHA256", "SERVICEIT_B2B_RELEASE_HEAD_SHA")):
        need(mode == "classifier-v1", "CLASSIFIER_ENTRY_MODE_INVALID")
        return classifier_release_entrypoint(ref)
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
