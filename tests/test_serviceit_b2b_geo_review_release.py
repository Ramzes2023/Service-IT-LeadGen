"""Offline tests: host adapter cannot write before durable read-back and attestation."""
import json
from pathlib import Path

import pytest

from ops import serviceit_b2b_geo_review_release as release


@pytest.fixture
def case(tmp_path, monkeypatch):
    stage = tmp_path
    stage.chmod(0o700)
    rec = b"VALUE = 1\n"
    snap = b"VALUE = 2\n"
    (stage / "serviceit_b2b_geo_review_recovery.py").write_bytes(rec)
    (stage / "serviceit_b2b_geo_review_snapshot.py").write_bytes(snap)
    pins = dict(container="a"*64, image="sha256:"+"b"*64, geo_sha="c"*64,
                bridge_sha="d"*64, recovery_sha=release.digest(rec),
                snapshot_sha=release.digest(snap), expected_snapshot="e"*64,
                release_sha="f"*40, run_id="46614980755")
    raw = json.dumps(dict(version=release.VERSION, release_sha=pins["release_sha"],
                          run_id=pins["run_id"], fingerprint=pins["expected_snapshot"],
                          row=dict(source_id=release.SOURCE, state="REVIEW",
                                   geo_attempts=3, card_id=None, write_started_at=None,
                                   geo_retry_at=None)),sort_keys=True).encode()
    calls = []
    def attest(*args):
        calls.append("attest")
    def docker(argv, *, data=None, timeout=60):
        compile(argv[-1],"probe.py","exec")
        if data is None:
            calls.append("capture")
            return raw
        calls.append("apply")
        saved = stage / ("recovery-"+pins["run_id"]+"-"+release.VERSION+".json")
        assert saved.read_bytes() == data == raw
        assert saved.stat().st_mode & 0o777 == 0o600
        assert (stage / "apply.started").is_file()
        assert not (stage / "apply.confirmed").exists()
        assert argv[:3] == ["exec","-i",pins["container"]]
        return b"RECOVERY_APPLIED=YES\n"
    monkeypatch.setattr(release,"_attest",attest)
    monkeypatch.setattr(release,"_docker",docker)
    return stage, pins, raw, calls


def test_recovery_after_durable_snapshot_and_two_attestations(case):
    stage,pins,raw,calls=case
    assert release.run_recovery(stage,**pins) == release.digest(raw)
    assert calls == ["attest","capture","attest","apply"]
    assert (stage / "apply.confirmed").is_file()


def test_repeat_refuses_overwrite_before_second_write(case):
    stage,pins,raw,calls=case
    release.run_recovery(stage,**pins)
    with pytest.raises(FileExistsError):
        release.run_recovery(stage,**pins)
    assert calls.count("apply") == 1


def test_source_pin_drift_stops_before_docker(case):
    stage,pins,_,calls=case
    (stage / "serviceit_b2b_geo_review_recovery.py").write_text("different")
    with pytest.raises(release.ReleaseBlocked,match="CANDIDATE_SOURCE_DRIFT"):
        release.run_recovery(stage,**pins)
    assert not calls


def test_container_drift_after_capture_stops_before_write(case,monkeypatch):
    stage,pins,_,calls=case
    def attest(*args):
        if "attest" in calls:
            raise release.ReleaseBlocked("WRITER_IDENTITY_DRIFT")
        calls.append("attest")
    monkeypatch.setattr(release,"_attest",attest)
    with pytest.raises(release.ReleaseBlocked,match="IDENTITY_DRIFT"):
        release.run_recovery(stage,**pins)
    assert calls == ["attest","capture"]
    assert not (stage / "apply.started").exists()


def test_invalid_snapshot_stops_before_write(case,monkeypatch):
    stage,pins,_,calls=case
    monkeypatch.setattr(release,"_docker",lambda *a,**k: b"{}")
    with pytest.raises(release.ReleaseBlocked,match="SNAPSHOT_INVALID"):
        release.run_recovery(stage,**pins)
    assert not (stage / "apply.started").exists()


def test_uncertain_result_keeps_marker_and_never_retries(case,monkeypatch):
    stage,pins,raw,calls=case
    def docker(argv,*,data=None,timeout=60):
        if data is None:
            return raw
        calls.append("apply")
        raise release.ReleaseBlocked("DOCKER_RESULT_UNCONFIRMED")
    monkeypatch.setattr(release,"_docker",docker)
    with pytest.raises(release.ReleaseBlocked,match="RESULT_UNCONFIRMED"):
        release.run_recovery(stage,**pins)
    assert calls.count("apply") == 1
    assert (stage / "apply.started").is_file()
    assert not (stage / "apply.confirmed").exists()


def test_nonprivate_stage_stops(case):
    stage,pins,_,calls=case
    stage.chmod(0o755)
    with pytest.raises(release.ReleaseBlocked,match="STAGE_NOT_PRIVATE"):
        release.run_recovery(stage,**pins)
    assert not calls


def test_exact_writer_attestation(monkeypatch):
    container="a"*64
    image="sha256:"+"b"*64
    geo="c"*64
    bridge="d"*64
    def docker(argv,**kwargs):
        if argv[0]=="inspect":
            return json.dumps([dict(Id=container,Image=image,State=dict(Running=True))]).encode()
        assert argv[1]==container
        return ((geo if argv[-1].endswith("moscow_geo.py") else bridge)+"  source\n").encode()
    monkeypatch.setattr(release,"_docker",docker)
    release._attest(container,image,geo,bridge)
    with pytest.raises(release.ReleaseBlocked,match="IDENTITY_DRIFT"):
        release._attest(container,"sha256:"+"0"*64,geo,bridge)
    with pytest.raises(release.ReleaseBlocked,match="SOURCE_DRIFT"):
        release._attest(container,image,"0"*64,bridge)
