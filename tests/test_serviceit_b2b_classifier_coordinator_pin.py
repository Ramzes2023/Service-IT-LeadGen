"""Offline coordinator Compose pin witness tests. No Docker or live configuration."""
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("core_pin_gate", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def pin_case(tmp_path, monkeypatch):
    monkeypatch.setattr(cutover.Path, "home", lambda: tmp_path)
    root = tmp_path / "serviceit"
    config = root / "config"
    config.mkdir(parents=True)
    stage = root / "stage"
    stage.mkdir(mode=0o700)
    env = config / "vps.env"
    env.write_text("NOT_FOR_LOGGING=example\n")
    env.chmod(0o600)
    base, override = config / "base.yml", config / "other.yml"
    base.touch()
    override.touch()
    pin = config / "native-five-minute-core-image.compose.yml"
    old, new = "sha256:" + "1"*64, "sha256:" + "2"*64
    old_bytes = ('services:\n  coordinator:\n    image: "' + old
                 + '"\n    pull_policy: never\n').encode()
    pin.write_bytes(old_bytes)
    pin.chmod(0o600)
    ident = "3"*64
    labels = {"com.docker.compose.project": "serviceit-leadgen-vps",
              "com.docker.compose.service": "coordinator",
              "com.docker.compose.project.config_files": ",".join(map(str, (base, pin, override)))}
    monkeypatch.setattr(cutover, "inspect", lambda name: {
        "Id": ident, "Image": old, "State": {"Running": True},
        "Config": {"Labels": labels}})
    events = []
    drift = {}
    monkeypatch.setattr(cutover, "_verify_classifier_originals",
                        lambda *a: events.append("verify"))
    monkeypatch.setattr(cutover, "classifier_image_id", lambda image: image)
    monkeypatch.setattr(cutover, "classifier_image_hash", lambda image: "b"*64)

    def render(argv):
        assert argv[:4] == ["docker", "compose", "--env-file", str(env)]
        assert argv[-3:] == ["config", "--format", "json"]
        paths = [Path(argv[i+1]) for i in range(len(argv)-1) if argv[i] == "-f"]
        assert paths[0] == base and paths[-1] == override
        candidate = paths[1] != pin
        if candidate:
            assert paths[1] in (stage / "coordinator-pin-candidate.yml",
                                stage / "coordinator-pin-original.yml")
        pin_bytes = paths[1].read_text()
        assert (new in pin_bytes) != (old in pin_bytes)
        data = {"services": {
            "coordinator": {"image": new if new in pin_bytes else old, "pull_policy": "never"},
            "neighbor": {"image": "unchanged"}},
            "networks": {"default": {"name": "unchanged"}}}
        if candidate and drift.get("neighbor"):
            data["services"]["neighbor"]["image"] = "unexpected"
        if candidate and drift.get("top_level"):
            data["networks"]["default"]["name"] = "unexpected"
        if drift.get("shared_neighbor"):
            data["services"]["neighbor"]["image"] = "unexpected"
        if drift.get("shared_top_level"):
            data["networks"]["default"]["name"] = "unexpected"
        if candidate and drift.get("pin"):
            pin.write_bytes(b"changed")
        events.append("trial" if candidate else "render")
        return SimpleNamespace(stdout=json.dumps(data))

    monkeypatch.setattr(cutover, "run", render)
    return (stage, (ident, old), new, "a"*64, "b"*64), pin, old_bytes, events, drift


def test_staged_exact_pins_preserve_live_config_and_precedence(pin_case):
    args, pin, old_bytes, events, _ = pin_case
    result = cutover.prepare_classifier_coordinator_pin_witness(*args)
    assert pin.read_bytes() == old_bytes
    assert (args[0] / "coordinator-pin-original.yml").read_bytes() == old_bytes
    candidate = args[0] / "coordinator-pin-candidate.yml"
    assert candidate.stat().st_mode & 0o077 == 0
    assert result["candidate_pin_sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    assert result["original_pin_sha256"] == hashlib.sha256(old_bytes).hexdigest()
    assert events == ["verify", "render", "trial", "render", "verify"]


@pytest.mark.parametrize("kind", ["neighbor", "top_level"])
def test_any_non_image_config_drift_blocks_witness(pin_case, kind):
    args, pin, old_bytes, _, drift = pin_case
    drift[kind] = True
    with pytest.raises(cutover.Blocked, match="NON_IMAGE_DRIFT"):
        cutover.prepare_classifier_coordinator_pin_witness(*args)
    assert pin.read_bytes() == old_bytes
    assert not (args[0] / "coordinator-pin-original.yml").exists()


def test_live_pin_drift_blocks_witness(pin_case):
    args, _, _, _, drift = pin_case
    drift["pin"] = True
    with pytest.raises(cutover.Blocked, match="ORIGINAL_DRIFT"):
        cutover.prepare_classifier_coordinator_pin_witness(*args)
    assert not (args[0] / "coordinator-pin-original.yml").exists()


def test_unknown_pin_format_refused_before_render(pin_case):
    args, pin, _, events, _ = pin_case
    pin.write_bytes(pin.read_bytes() + b"# unreviewed content\n")
    with pytest.raises(cutover.Blocked, match="FORMAT_DRIFT"):
        cutover.prepare_classifier_coordinator_pin_witness(*args)
    assert events == []


def test_exact_pin_transition_and_rollback_preserve_staged_witness(pin_case):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    stage = args[0]
    candidate = (stage / "coordinator-pin-candidate.yml").read_bytes()
    assert cutover.transition_classifier_coordinator_pin(
        stage, witness, target="candidate") == args[2]
    assert pin.read_bytes() == candidate
    assert pin.stat().st_mode & 0o077 == 0
    assert cutover.transition_classifier_coordinator_pin(
        stage, witness, target="original") == args[1][1]
    assert pin.read_bytes() == old_bytes
    assert (stage / "coordinator-pin-original.yml").read_bytes() == old_bytes
    assert (stage / "coordinator-pin-candidate.yml").read_bytes() == candidate
    assert not list(pin.parent.glob(".b2b-pin-*"))


def test_pin_transition_rejects_repeated_promotion(pin_case):
    args, pin, _, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    previous = pin.read_bytes()
    with pytest.raises(cutover.Blocked, match="TRANSITION_BYTES_DRIFT"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.read_bytes() == previous


@pytest.mark.parametrize("filename", ["coordinator-pin-original.yml",
                                     "coordinator-pin-candidate.yml"])
def test_pin_transition_blocks_staged_drift(pin_case, filename):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    (args[0] / filename).write_bytes(b"unexpected")
    with pytest.raises(cutover.Blocked, match="TRANSITION_FILE_UNTRUSTED"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.read_bytes() == old_bytes


def test_pin_transition_blocks_live_symlink(pin_case):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    unrelated = pin.parent / "unrelated.yml"
    unrelated.write_bytes(old_bytes)
    unrelated.chmod(0o600)
    pin.unlink()
    pin.symlink_to(unrelated)
    with pytest.raises(cutover.Blocked, match="TRANSITION_FILE_UNTRUSTED"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.is_symlink() and unrelated.read_bytes() == old_bytes


def test_pin_transition_does_not_repeat_uncertain_replace(pin_case, monkeypatch):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    real_replace = cutover.os.replace
    calls = []
    def uncertain(source, destination):
        calls.append(destination)
        real_replace(source, destination)
        raise OSError("uncertain")
    monkeypatch.setattr(cutover.os, "replace", uncertain)
    with pytest.raises(cutover.Blocked, match="TRANSITION_IO_UNCERTAIN"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert calls == [pin]
    assert pin.read_bytes() != old_bytes
    assert not list(pin.parent.glob(".b2b-pin-*"))


@pytest.mark.parametrize("kind", ["shared_neighbor", "shared_top_level"])
def test_promotion_refuses_shared_compose_drift_after_preparation(pin_case, kind):
    args, pin, old_bytes, _, drift = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    drift[kind] = True
    with pytest.raises(cutover.Blocked, match="COMPOSE_ORIGINAL_DRIFT"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.read_bytes() == old_bytes
    assert not list(pin.parent.glob(".b2b-pin-*"))


def test_promotion_refuses_candidate_render_drift_after_preparation(pin_case):
    args, pin, old_bytes, _, drift = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    drift["neighbor"] = True
    with pytest.raises(cutover.Blocked, match="COMPOSE_CANDIDATE_DRIFT"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.read_bytes() == old_bytes


def test_promotion_refuses_missing_whole_project_witness(pin_case):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    digest = args[0] / "coordinator-compose-original.sha256"
    assert digest.stat().st_mode & 0o077 == 0
    assert len(digest.read_bytes()) == 65
    digest.unlink()
    with pytest.raises(cutover.Blocked, match="COMPOSE_WITNESS_UNTRUSTED"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.read_bytes() == old_bytes


def test_reconcile_pin_is_read_only_for_both_exact_states(pin_case, monkeypatch):
    args, pin, old_bytes, _, _ = pin_case
    stage = args[0]
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    assert cutover.reconcile_classifier_coordinator_pin(stage, witness) == "original"
    cutover.transition_classifier_coordinator_pin(stage, witness, target="candidate")
    candidate = pin.read_bytes()

    def no_write(*a, **k):
        pytest.fail("reconciliation must never replace a file or run Docker")

    monkeypatch.setattr(cutover.os, "replace", no_write)
    monkeypatch.setattr(cutover, "run", no_write)
    assert cutover.reconcile_classifier_coordinator_pin(stage, witness) == "candidate"
    assert pin.read_bytes() == candidate
    assert (stage / "coordinator-pin-original.yml").read_bytes() == old_bytes


@pytest.mark.parametrize("applied", [False, True])
def test_reconcile_after_uncertain_pin_replace(pin_case, monkeypatch, applied):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    real_replace = cutover.os.replace
    calls = []

    def uncertain(source, destination):
        calls.append(destination)
        if applied:
            real_replace(source, destination)
        raise OSError("uncertain")

    monkeypatch.setattr(cutover.os, "replace", uncertain)
    with pytest.raises(cutover.Blocked, match="TRANSITION_IO_UNCERTAIN"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert cutover.reconcile_classifier_coordinator_pin(args[0], witness) == (
        "candidate" if applied else "original")
    assert calls == [pin]
    assert (pin.read_bytes() != old_bytes) == applied


def test_reconcile_unknown_same_length_pin_blocks(pin_case):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    unknown = old_bytes.replace(b"1" * 64, b"9" * 64)
    pin.write_bytes(unknown)
    with pytest.raises(cutover.Blocked, match="RECONCILE_UNKNOWN"):
        cutover.reconcile_classifier_coordinator_pin(args[0], witness)
    assert pin.read_bytes() == unknown


@pytest.mark.parametrize("target", ["coordinator-pin-original.yml",
                                    "coordinator-pin-candidate.yml"])
def test_reconcile_refuses_staged_drift(pin_case, target):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    path = args[0] / target
    path.write_bytes(b"x" * len(path.read_bytes()))
    with pytest.raises(cutover.Blocked, match="RECONCILE_STAGED_DRIFT"):
        cutover.reconcile_classifier_coordinator_pin(args[0], witness)
    assert pin.read_bytes() == old_bytes


def test_reconcile_refuses_hardlinked_live_pin(pin_case):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    alias = pin.parent / "alias.yml"
    cutover.os.link(pin, alias)
    with pytest.raises(cutover.Blocked, match="RECONCILE_FILE_UNTRUSTED"):
        cutover.reconcile_classifier_coordinator_pin(args[0], witness)
    assert alias.read_bytes() == old_bytes


def test_reconcile_refuses_live_symlink(pin_case):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    alias = pin.parent / "alias.yml"
    alias.write_bytes(old_bytes)
    alias.chmod(0o600)
    pin.unlink()
    pin.symlink_to(alias)
    with pytest.raises(cutover.Blocked, match="RECONCILE_IO_UNCERTAIN"):
        cutover.reconcile_classifier_coordinator_pin(args[0], witness)
    assert pin.is_symlink() and alias.read_bytes() == old_bytes


def test_promotion_accepts_explicitly_fenced_exact_original(pin_case, monkeypatch):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    old_inspect = cutover.inspect

    def stopped(name):
        doc = old_inspect(name)
        doc["State"] = {"Running": False, "Status": "exited",
                        "Restarting": False, "Paused": False, "Dead": False}
        return doc

    monkeypatch.setattr(cutover, "inspect", stopped)
    assert cutover.transition_classifier_coordinator_pin(
        args[0], witness, target="candidate", coordinator_stopped=True) == args[2]
    assert pin.read_bytes() != old_bytes
    assert cutover.reconcile_classifier_coordinator_pin(args[0], witness) == "candidate"


@pytest.mark.parametrize("drift", ["running", "restarting", "paused", "dead",
                                    "status", "missing", "identity", "late_restart"])
def test_fenced_promotion_refuses_untrusted_coordinator_before_pin_write(
        pin_case, monkeypatch, drift):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    old_inspect = cutover.inspect
    count = 0

    def stopped(name):
        nonlocal count
        count += 1
        doc = old_inspect(name)
        state = {"Running": False, "Status": "exited", "Restarting": False,
                 "Paused": False, "Dead": False}
        if drift == "running" or (drift == "late_restart" and count > 1):
            state["Running"] = True
        elif drift == "restarting":
            state["Restarting"] = True
        elif drift == "paused":
            state["Paused"] = True
        elif drift == "dead":
            state["Dead"] = True
        elif drift == "status":
            state["Status"] = "created"
        elif drift == "missing":
            del state["Restarting"]
        elif drift == "identity":
            doc["Id"] = "9" * 64
        doc["State"] = state
        return doc

    monkeypatch.setattr(cutover, "inspect", stopped)
    with pytest.raises(cutover.Blocked, match="PIN_IDENTITY_DRIFT"):
        cutover.transition_classifier_coordinator_pin(
            args[0], witness, target="candidate", coordinator_stopped=True)
    assert pin.read_bytes() == old_bytes
    assert not list(pin.parent.glob(".b2b-pin-*"))



@pytest.mark.parametrize("drift", [None, "shared_neighbor", "shared_top_level",
                                    "neighbor", "top_level", "running", "identity",
                                    "late_restart"])
def test_fenced_prestart_rollback_requires_exact_original_and_whole_compose(
        pin_case, monkeypatch, drift):
    args, pin, old_bytes, _, render_drift = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    old_inspect = cutover.inspect
    count = 0

    def stopped(name):
        nonlocal count
        count += 1
        doc = old_inspect(name)
        doc["State"] = {"Running": drift == "running" or
                         (drift == "late_restart" and count > 3),
                        "Status": "exited", "Restarting": False,
                        "Paused": False, "Dead": False}
        if drift == "identity":
            doc["Id"] = "9" * 64
        return doc

    # Apply the candidate pin before simulating failure, with the original
    # container still present. No actual container is started or recreated.
    cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    candidate_bytes = pin.read_bytes()
    monkeypatch.setattr(cutover, "inspect", stopped)
    count = 2 if drift == "late_restart" else 0
    if drift in {"shared_neighbor", "shared_top_level", "neighbor", "top_level"}:
        render_drift[drift] = True
    if drift is None:
        assert cutover.transition_classifier_coordinator_pin(
            args[0], witness, target="original", coordinator_stopped=True) == args[1][1]
        assert pin.read_bytes() == old_bytes
        assert cutover.reconcile_classifier_coordinator_pin(args[0], witness) == "original"
    else:
        with pytest.raises(cutover.Blocked):
            cutover.transition_classifier_coordinator_pin(
                args[0], witness, target="original", coordinator_stopped=True)
        assert pin.read_bytes() == candidate_bytes
    assert not list(pin.parent.glob(".b2b-pin-*"))


@pytest.mark.parametrize("filename", ["live", "coordinator-pin-original.yml",
                                      "coordinator-pin-candidate.yml"])
def test_pin_transition_refuses_hardlinked_evidence(pin_case, filename):
    args, pin, old_bytes, _, _ = pin_case
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    target = pin if filename == "live" else args[0] / filename
    alias = target.parent / "unexpected-alias.yml"
    cutover.os.link(target, alias)
    previous = target.read_bytes()
    with pytest.raises(cutover.Blocked, match="TRANSITION_FILE_UNTRUSTED"):
        cutover.transition_classifier_coordinator_pin(args[0], witness, target="candidate")
    assert pin.read_bytes() == old_bytes
    assert alias.read_bytes() == previous
    assert not list(pin.parent.glob(".b2b-pin-*"))


@pytest.fixture
def started_core_case(pin_case, monkeypatch):
    args, pin, _, events, drift = pin_case
    stage, (old_id, _), new_image, _, new_sha = args
    witness = cutover.prepare_classifier_coordinator_pin_witness(*args)
    cutover.transition_classifier_coordinator_pin(stage, witness, target="candidate")
    original = cutover.inspect(cutover.CORE)
    candidate_id = "4"*64
    doc = dict(original, Id=candidate_id, Image=new_image,
               State={"Status": "running", "Running": True, "Restarting": False,
                      "Paused": False, "Dead": False})
    monkeypatch.setattr(cutover, "inspect", lambda name: doc)
    render = cutover.run
    source = {"hash": new_sha}

    def read_only(argv, **kwargs):
        if argv[:2] == ["docker", "exec"]:
            assert argv[2:] == [candidate_id, "python", "-B", "-c",
                                cutover.CLASSIFIER_HASH_CODE]
            events.append("source")
            return SimpleNamespace(stdout=source["hash"])
        return render(argv)

    monkeypatch.setattr(cutover, "run", read_only)
    return stage, witness, candidate_id, new_sha, pin, doc, drift, source, events


def test_started_core_attests_exact_running_source_and_whole_compose(started_core_case):
    stage, witness, ident, sha, pin, _, _, _, events = started_core_case
    before = pin.read_bytes()
    assert cutover.attest_classifier_started_coordinator(stage, witness, ident, sha) == ident
    assert pin.read_bytes() == before
    assert events.count("source") == 2


@pytest.mark.parametrize("kind", ["wrong_id", "wrong_image", "restarting", "paused", "dead",
                                  "stopped", "wrong_source", "neighbor", "top_level",
                                  "original_pin", "unknown_pin"])
def test_started_core_refuses_unverified_candidate(started_core_case, kind):
    stage, witness, ident, sha, pin, doc, drift, source, _ = started_core_case
    if kind == "wrong_id":
        doc["Id"] = "5"*64
    elif kind == "wrong_image":
        doc["Image"] = witness["original_image"]
    elif kind in ("restarting", "paused", "dead"):
        doc["State"][kind.capitalize()] = True
    elif kind == "stopped":
        doc["State"]["Running"] = False
        doc["State"]["Status"] = "exited"
    elif kind == "wrong_source":
        source["hash"] = "c"*64
    elif kind == "neighbor":
        drift["shared_neighbor"] = True
    elif kind == "top_level":
        drift["shared_top_level"] = True
    elif kind == "original_pin":
        pin.write_bytes((stage / "coordinator-pin-original.yml").read_bytes())
    else:
        pin.write_bytes(b"x" * len(pin.read_bytes()))
    before = pin.read_bytes()
    with pytest.raises(cutover.Blocked):
        cutover.attest_classifier_started_coordinator(stage, witness, ident, sha)
    assert pin.read_bytes() == before
