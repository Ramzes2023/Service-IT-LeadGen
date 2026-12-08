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
            assert paths[1] == stage / "coordinator-pin-candidate.yml"
            assert new in paths[1].read_text()
        data = {"services": {
            "coordinator": {"image": new if candidate else old, "pull_policy": "never"},
            "neighbor": {"image": "unchanged"}},
            "networks": {"default": {"name": "unchanged"}}}
        if candidate and drift.get("neighbor"):
            data["services"]["neighbor"]["image"] = "unexpected"
        if candidate and drift.get("top_level"):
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
