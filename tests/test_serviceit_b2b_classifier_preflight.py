"""Offline provenance and actual-stdout tests for the guarded plan rehearsal."""
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-classifier-preflight.py"
SPEC = importlib.util.spec_from_file_location("classifier_preflight", PATH)
pre = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pre)

HEAD = "a" * 40
RUN = 12345678
STAMP = "2026-12-06T14:25:37.8835476Z"
START = pre.epoch("2026-12-06T14:24:22Z")
END = pre.epoch("2026-12-06T14:25:48Z")


def audit():
    return dict(id=RUN, workflow_id=pre.AUDIT[0], path=pre.AUDIT[1],
                repository={"full_name": pre.REPO}, head_repository={"full_name": pre.REPO},
                head_sha=HEAD, head_branch="main", event="issue_comment",
                status="completed", conclusion="success", run_attempt=12,
                actor={"login": pre.OWNER}, triggering_actor={"login": pre.OWNER})


def test_valid_run():
    assert pre.validate_run(audit(), RUN, pre.AUDIT, HEAD, "main", "issue_comment") == 12


@pytest.mark.parametrize("key,value", [
    ("workflow_id", 9), ("head_sha", "b" * 40), ("event", "pull_request"),
    ("conclusion", "skipped"), ("run_attempt", True),
    ("triggering_actor", {"login": "other"}), ("head_repository", {"full_name": "other/repo"}),
])
def test_bad_provenance(key, value):
    doc = audit()
    doc[key] = value
    with pytest.raises(ValueError):
        pre.validate_run(doc, RUN, pre.AUDIT, HEAD, "main", "issue_comment")


def test_jobs_attempt_and_completion():
    job = dict(id=42, name="audit", run_id=RUN, run_attempt=12, head_sha=HEAD,
               status="completed", conclusion="success")
    doc = dict(total_count=1, jobs=[job])
    assert pre.validate_jobs(doc, RUN, 12, HEAD, 1, {"audit"}) == [job]
    for key, value in [("run_attempt", 11), ("conclusion", "skipped"), ("head_sha", "b" * 40)]:
        with pytest.raises(ValueError):
            pre.validate_jobs(dict(total_count=1, jobs=[dict(job, **{key: value})]),
                              RUN, 12, HEAD, 1, {"audit"})
    with pytest.raises(ValueError):
        pre.validate_jobs(dict(total_count=2, jobs=[job]), RUN, 12, HEAD, 1, {"audit"})


def records():
    values = dict(pre.PROOFS)
    values.update({k: v for k, v in pre.plan.REQUIRED.items()
                   if not k.startswith("B2B_CLASSIFIER_")})
    for i, role in enumerate(pre.plan.ROLES, 1):
        p = "B2B_CLASSIFIER_" + role + "_"
        values.update({p + "CONTAINER": str(i) * 64, p + "IMAGE": "sha256:" + "a" * 64,
                       p + "SOURCE": "b" * 64, p + "IMAGE_SOURCE": "b" * 64,
                       p + "MATCH_MAIN": "YES", p + "IMAGE_MATCH_RUNNING": "YES"})
    return values


def stdout(values):
    return "\n".join(f"{STAMP} {k}={v}" for k, v in values.items())


def test_actual_stdout_only():
    raw = stdout(records())
    echo = STAMP + " \x1b[36;1mB2B_EXACT_PG_WRITES=999\x1b[0m"
    assert len(pre.plan.parse_status(pre.extract_status(echo + "\n" + raw, START, END))) == 21
    with pytest.raises(ValueError):
        pre.extract_status(raw + "\n" + STAMP + " B2B_EXACT_PG_WRITES=0", START, END)


@pytest.mark.parametrize("key,value", [
    ("B2B_EXACT_PG_WRITES", "1"), ("B2B_EXACT_DUPLICATE_CONTROL", "NO"),
    ("B2B_EXACT_INTAKE_PENDING_COUNT", "1"), ("B2B_CLASSIFIER_WRITER_MATCH_MAIN", "NO"),
])
def test_bad_audit_value(key, value):
    data = records()
    data[key] = value
    with pytest.raises(ValueError):
        pre.extract_status(stdout(data), START, END)


def test_missing_record_and_time_window():
    data = records()
    del data["B2B_EXACT_PG_WRITES"]
    with pytest.raises(ValueError):
        pre.extract_status(stdout(data), START, END)
    with pytest.raises(ValueError):
        pre.extract_status(stdout(records()), END, END + 1)


def test_discovery_uses_exact_head_and_latest_attempt(monkeypatch):
    docs = [
        dict(id=12345678, head_sha=HEAD, head_branch=pre.BRANCH, event="push",
             workflow_id=pre.CI[0][0], updated_at="2026-12-06T14:00:00Z",
             status="completed", conclusion="success"),
        dict(id=12345679, head_sha=HEAD, head_branch=pre.BRANCH, event="push",
             workflow_id=pre.CI[0][0], updated_at="2026-12-06T14:01:00Z",
             status="completed", conclusion="failure"),
        dict(id=12345680, head_sha="b" * 40, head_branch=pre.BRANCH, event="push",
             workflow_id=pre.CI[0][0], updated_at="2026-12-06T14:02:00Z"),
    ]
    monkeypatch.setattr(pre, "api", lambda path: {"workflow_runs": docs})
    assert pre.discover_run(pre.CI[0], HEAD, pre.BRANCH, "push")["id"] == 12345679
    assert pre.discover_run(pre.CI[1], HEAD, pre.BRANCH, "push") is None


def test_discover_ci_fails_closed(monkeypatch):
    monkeypatch.setattr(pre, "discover_run", lambda *args: {
        "id": 12345678, "status": "completed", "conclusion": "failure"})
    with pytest.raises(ValueError, match="DISCOVERED_CI_FAILED"):
        pre.discover_ci(HEAD)


def test_discover_ci_returns_only_successful_ids(monkeypatch):
    monkeypatch.setattr(pre, "discover_run", lambda workflow, *args: {
        "id": 12345678 if workflow == pre.CI[0] else 12345679,
        "status": "completed", "conclusion": "success"})
    assert pre.discover_ci(HEAD) == [12345678, 12345679]


def test_rehearsal_diagnostic_does_not_expose_exception_payload():
    assert pre.diagnostic_code(pre.GateError("STALE_AUDIT")) == "STALE_AUDIT"
    assert pre.diagnostic_code(pre.GateError("untrusted private payload")) == "VALIDATION_FAILED"
    assert pre.diagnostic_code(ValueError("STALE_AUDIT")) == "VALIDATION_FAILED"
    assert pre.diagnostic_code(pre.subprocess.CalledProcessError(
        1, ["private command"], stderr=b"private payload")) == "COMMAND_FAILED"
    assert pre.diagnostic_code(pre.subprocess.TimeoutExpired(
        ["private command"], 60)) == "COMMAND_TIMEOUT"
    assert pre.diagnostic_code(RuntimeError("private payload")) == "UNCLASSIFIED_FAILURE"


def test_rehearsal_all_local_gate_codes_are_allowlisted():
    import ast
    tree = ast.parse(PATH.read_text(encoding="utf-8"))
    codes = {node.args[1].value for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id == "need" and len(node.args) == 2
             and isinstance(node.args[1], ast.Constant)}
    assert codes <= pre.SAFE_GATE_CODES
