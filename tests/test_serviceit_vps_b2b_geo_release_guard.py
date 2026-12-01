"""Fail-closed contract for the B2B one-module Moscow-only release."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops/serviceit_vps_b2b_writer_geo_upgrade.py"
WORKFLOW = ROOT / ".github/workflows/serviceit-vps-b2b-moscow-ingest-guarded-rollout.yml"


@pytest.fixture
def release():
    spec = importlib.util.spec_from_file_location("geo_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def good_controls(release):
    return {"GEO_SAMPLE_" + k: v for k, v in release.CONTROLS.items()} | {
        "GEO_CRM_WRITES": "0", "GEO_PG_WRITES": "0",
    }


@pytest.mark.parametrize("key,value", [
    ("GEO_SAMPLE_4699964", "UNKNOWN"), ("GEO_SAMPLE_4677837", "MOSCOW"),
    ("GEO_SAMPLE_4677923", "OUTSIDE"), ("GEO_PG_WRITES", "1"),
    ("GEO_CRM_WRITES", "1"),
])
def test_bad_live_control_blocks(release, key, value):
    values = good_controls(release)
    values[key] = value
    with pytest.raises(release.Blocked):
        release.require_control_results(values, 0)


def test_missing_control_and_nonzero_rc_block(release):
    values = good_controls(release)
    release.require_control_results(values, 0)
    with pytest.raises(release.Blocked):
        release.require_control_results(values, 1)
    del values["GEO_SAMPLE_4699964"]
    with pytest.raises(release.Blocked):
        release.require_control_results(values, 0)


def test_exact_runtime_environment_and_strict_geo_gate(release):
    base = {"Config": {"Env": ["PATH=/usr/bin"]}}
    env = {release.GEO_FLAG: "YES"}
    old = {"Config": {"Env": ["PATH=/usr/bin", release.GEO_FLAG + "=YES"]}}
    release.verify_env_reconstruction(old, base, env)
    old["Config"]["Env"].append("UNREVIEWED_RUNTIME_OVERRIDE=1")
    with pytest.raises(release.Blocked, match="WRITER_UNREVIEWED_ENV_DRIFT"):
        release.verify_env_reconstruction(old, base, env)
    old["Config"]["Env"] = ["PATH=/usr/bin", release.GEO_FLAG + "=NO"]
    with pytest.raises(release.Blocked, match="MOSCOW_GATE_NOT_STRICT"):
        release.verify_env_reconstruction(old, base, {release.GEO_FLAG: "NO"})


def test_rollback_does_not_remove_original_after_uncertain_rename(release, monkeypatch):
    calls = []
    original = {"Id": "original", "State": {"Running": True}}
    monkeypatch.setattr(release, "inspect", lambda name: original)
    monkeypatch.setattr(release, "env_of", lambda doc: {release.GEO_FLAG: "YES"})

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(release, "run", run)
    assert release.rollback("writer", "backup", "original")
    assert all(args[:2] != ["docker", "rm"] for args in calls)


def test_rollback_rejects_unrelated_backup(release, monkeypatch):
    calls = []
    monkeypatch.setattr(release, "inspect", lambda name: {"Id": "unrelated"})

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(release, "run", run)
    assert not release.rollback("writer", "backup", "original")
    assert all(args[:2] != ["docker", "rm"] for args in calls)


def test_only_geo_file_and_no_receiver_restart(release):
    source = SCRIPT.read_text()
    workflow = WORKFLOW.read_text()
    assert release.MODULE == "serviceit_b2b_moscow_geo.py"
    assert 'files=(serviceit_b2b_moscow_geo.py)' in workflow
    assert 'B2B_GEO_RECEIVER_UNCHANGED=YES' in workflow
    assert 'B2B_GEO_ROLLBACK_SNAPSHOT=YES' in workflow
    assert 'GEO_FLAG: "YES"' in source
    assert 'env["SERVICEIT_B2B_MOSCOW_ONLY_ENABLED"]=' not in source
    assert '"docker","stop","--time","20",RECEIVER' not in source
    assert '"docker","rename",RECEIVER' not in source
    assert source.index("canary(candidate_id,env,WRITER)") < source.index('run(["docker","rename",WRITER,backup])')
    assert source.index("source_probe(candidate_id)") < source.index('run(["docker","rename",WRITER,backup])')


@pytest.mark.parametrize("rc,stdout,allowed", [(0, "0\\n", True), (0, "1\\n", False),
                                              (2, "0\\n", False), (0, "", False)])
def test_pending_gate_has_explicit_readonly_transaction(release, monkeypatch, rc, stdout, allowed):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=rc, stdout=stdout.replace("\\n", "\n"))
    monkeypatch.setattr(release, "run", run)
    if allowed:
        release.require_empty_pending_queue("writer")
    else:
        with pytest.raises(release.Blocked, match="B2B_PENDING_QUEUE_NONEMPTY_NO_SWAP"):
            release.require_empty_pending_queue("writer")
    code = calls[0][-1]
    compile(code, "<queue-probe>", "exec")
    assert "with db(dict(os.environ)) as con, con.transaction():" in code
    assert "SET TRANSACTION READ ONLY" in code
    assert "SHOW transaction_read_only" in code
    assert code.index("con.transaction()") < code.index("SET TRANSACTION READ ONLY") < code.index("SELECT count(*)")


@pytest.mark.parametrize("key", ["Id", "Image"])
def test_attestation_identity_drift_blocks_before_build(release, key):
    info = {"Id": release.ATTESTED_WRITER_ID, "Image": release.ATTESTED_IMAGE_ID}
    release.require_attested_original(info)
    info[key] = "changed"
    with pytest.raises(release.Blocked, match="B2B_ATTESTED_ORIGINAL_CHANGED"):
        release.require_attested_original(info)
