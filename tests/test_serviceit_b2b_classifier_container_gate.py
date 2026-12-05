"""Offline configuration gate for unstarted classifier containers."""
import copy
import importlib.util
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("classifier_container_gate", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def pair(monkeypatch):
    name = cutover.WRITER
    old_id, new_id = "1" * 64, "2" * 64
    old_img, new_img = "sha256:" + "3" * 64, "sha256:" + "4" * 64
    original = {
        "Id": old_id, "Image": old_img,
        "State": {"Status": "running", "Running": True},
        "RestartCount": 0,
        "Config": {
            "Image": old_img, "Hostname": old_id[:12],
            "Env": [f"{k}={v}" for k, v in cutover.REQUIRED_ENV[name].items()]
                   + ["EXTRA_RUNTIME_VALUE=not-for-logs"],
            "Entrypoint": ["python"], "Cmd": ["-m", "worker"],
            "User": "10001:10001", "WorkingDir": "/app",
            "Labels": {"component": "writer"},
            "Healthcheck": {"Test": ["CMD", "true"]},
        },
        "HostConfig": {
            "NetworkMode": "host", "ReadonlyRootfs": True,
            "RestartPolicy": {"Name": "unless-stopped"},
            "Memory": 419430400, "PidsLimit": 128,
            "SecurityOpt": ["no-new-privileges"], "CapDrop": ["ALL"],
            "Tmpfs": {"/tmp": "size=32m,mode=1777"},
        },
        "Mounts": [{"Type": "bind", "Source": "/private/" + Path(dest).name,
                    "Destination": dest, "RW": False}
                   for dest in sorted(cutover.MOUNTS[name])],
        "Path": "python", "Args": ["-m", "worker"],
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    candidate = copy.deepcopy(original)
    candidate.update(Id=new_id, Image=new_img,
                     State={"Status": "created", "Running": False, "Restarting": False})
    candidate["Config"].update(Image=new_img, Hostname=new_id[:12])
    monkeypatch.setattr(cutover, "inspect", lambda key: {name: original, new_id: candidate}[key])
    def no_mutation(*args, **kwargs):
        pytest.fail("configuration gate attempted a Docker command")
    monkeypatch.setattr(cutover, "run", no_mutation)
    return original, candidate, (name, old_id, old_img, new_id, new_img)


def test_created_candidate_matches_complete_runtime(pair):
    old, new, args = pair
    before = copy.deepcopy((old, new))
    assert cutover.verify_classifier_container_candidate(*args) == args[3]
    assert (old, new) == before


@pytest.mark.parametrize("section,key,value,code", [
    ("Config", "Env", ["EXTRA_RUNTIME_VALUE=lost"], "CLASSIFIER_CONTAINER_CONFIG_DRIFT"),
    ("Config", "Hostname", "different", "CLASSIFIER_CONTAINER_CONFIG_DRIFT"),
    ("Config", "Cmd", ["other"], "CLASSIFIER_CONTAINER_CONFIG_DRIFT"),
    ("Config", "Healthcheck", None, "CLASSIFIER_CONTAINER_CONFIG_DRIFT"),
    ("HostConfig", "Memory", 0, "CLASSIFIER_CONTAINER_HOST_CONFIG_DRIFT"),
    ("HostConfig", "SecurityOpt", [], "CLASSIFIER_CONTAINER_HOST_CONFIG_DRIFT"),
    ("HostConfig", "Tmpfs", {}, "CLASSIFIER_CONTAINER_HOST_CONFIG_DRIFT"),
    ("State", "Running", True, "CLASSIFIER_CANDIDATE_NOT_PRISTINE"),
    ("State", "Status", "exited", "CLASSIFIER_CANDIDATE_NOT_PRISTINE"),
    ("NetworkSettings", "Networks", {"host": {}, "bridge": {}}, "CLASSIFIER_CONTAINER_NETWORK_DRIFT"),
])
def test_drift_blocks_before_any_mutation(pair, section, key, value, code):
    _, new, args = pair
    new[section][key] = value
    with pytest.raises(cutover.Blocked, match=code) as exc:
        cutover.verify_classifier_container_candidate(*args)
    assert "not-for-logs" not in str(exc.value)


def test_secret_mount_cannot_be_writable(pair):
    _, new, args = pair
    new["Mounts"][0]["RW"] = True
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CONTAINER_SECRET_MOUNT_UNSAFE"):
        cutover.verify_classifier_container_candidate(*args)


def test_mount_source_drift_blocks(pair):
    _, new, args = pair
    new["Mounts"][0]["Source"] = "/wrong"
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CONTAINER_MOUNTS_DRIFT"):
        cutover.verify_classifier_container_candidate(*args)


def test_wrong_candidate_image_blocks(pair):
    _, new, args = pair
    new["Image"] = "sha256:" + "5" * 64
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CANDIDATE_CONTAINER_ID_DRIFT"):
        cutover.verify_classifier_container_candidate(*args)


def test_missing_host_limits_block(pair):
    _, new, args = pair
    del new["HostConfig"]["PidsLimit"]
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CONTAINER_CONFIG_INCOMPLETE"):
        cutover.verify_classifier_container_candidate(*args)


def test_explicit_hostname_preserved(pair):
    old, new, args = pair
    old["Config"]["Hostname"] = new["Config"]["Hostname"] = "writer-fixed"
    assert cutover.verify_classifier_container_candidate(*args) == args[3]


def test_create_payload_preserves_extra_environment_and_host_config(pair):
    old, _, args = pair
    before = copy.deepcopy(old)
    payload = cutover.classifier_candidate_create_payload(old, args[0], args[4])
    assert payload["Image"] == args[4]
    assert payload["Hostname"] == ""
    assert payload["Env"] == old["Config"]["Env"]
    assert payload["HostConfig"] == old["HostConfig"]
    assert payload["Cmd"] == old["Config"]["Cmd"]
    assert old == before


def test_create_payload_preserves_explicit_hostname(pair):
    old, _, args = pair
    old["Config"]["Hostname"] = "fixed-hostname"
    assert cutover.classifier_candidate_create_payload(
        old, args[0], args[4])["Hostname"] == "fixed-hostname"


@pytest.mark.parametrize("change,code", [
    ("volume", "CLASSIFIER_CREATE_VOLUME_UNSUPPORTED"),
    ("writable", "CLASSIFIER_CREATE_SECRET_MOUNT_UNSAFE"),
    ("privileged", "CLASSIFIER_CREATE_CONFIG_UNSAFE"),
    ("autoremove", "CLASSIFIER_CREATE_CONFIG_UNSAFE"),
])
def test_unsafe_create_payload_is_blocked(pair, change, code):
    old, _, args = pair
    if change == "volume":
        old["Mounts"][0]["Type"] = "volume"
    elif change == "writable":
        old["Mounts"][0]["RW"] = True
    elif change == "privileged":
        old["HostConfig"]["Privileged"] = True
    else:
        old["HostConfig"]["AutoRemove"] = True
    with pytest.raises(cutover.Blocked, match=code):
        cutover.classifier_candidate_create_payload(old, args[0], args[4])


def test_candidate_created_once_and_verified_without_start(pair, monkeypatch):
    from types import SimpleNamespace
    old, new, args = pair
    name, old_id, old_img, new_id, new_img = args
    candidate_name = name.removesuffix("-1") + "-classifier-candidate-1234567"
    calls = []
    monkeypatch.setattr(cutover, "classifier_image_id", lambda ref: ref)
    monkeypatch.setattr(cutover, "inspect", lambda key: {
        name: old, new_id: new, candidate_name: new}[key])

    def command(argv, **kwargs):
        assert argv == ["docker", "inspect", "--type", "container", candidate_name]
        assert kwargs == {"check": False}
        return SimpleNamespace(returncode=1)

    def create(target, payload):
        calls.append(target)
        assert payload["Image"] == new_img
        assert payload["Env"] == old["Config"]["Env"]
        return new_id

    monkeypatch.setattr(cutover, "run", command)
    monkeypatch.setattr(cutover, "_docker_create_local", create)
    assert cutover.create_classifier_container_candidate(
        name, "1234567", old_id, old_img, new_img) == new_id
    assert calls == [candidate_name]


def test_uncertain_create_not_retried_or_started(pair, monkeypatch):
    from types import SimpleNamespace
    _, _, args = pair
    name, old_id, old_img, _, new_img = args
    calls = []
    monkeypatch.setattr(cutover, "classifier_image_id", lambda ref: ref)
    monkeypatch.setattr(cutover, "run",
                        lambda *a, **k: SimpleNamespace(returncode=1))

    def uncertain(*args):
        calls.append(1)
        raise cutover.Blocked("CLASSIFIER_CREATE_RESULT_UNCERTAIN")

    monkeypatch.setattr(cutover, "_docker_create_local", uncertain)
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CREATE_RESULT_UNCERTAIN"):
        cutover.create_classifier_container_candidate(
            name, "1234567", old_id, old_img, new_img)
    assert calls == [1]


def test_remote_docker_context_rejected_before_connection(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(cutover, "run",
                        lambda *a, **k: SimpleNamespace(stdout="tcp://remote:2375"))
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CREATE_DOCKER_ENDPOINT_UNVERIFIED"):
        cutover._docker_create_local("candidate", {})
