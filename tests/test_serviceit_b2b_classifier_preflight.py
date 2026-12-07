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


@pytest.mark.parametrize("value", [None, "NO"])
def test_activation_lock_requires_actual_positive_attestation(value):
    data = records()
    key = "B2B_CLASSIFIER_ACTIVATION_LOCK_METADATA"
    if value is None:
        del data[key]
    else:
        data[key] = value
    echo = STAMP + " \x1b[36;1m" + key + "=YES\x1b[0m"
    with pytest.raises(ValueError):
        pre.extract_status(echo + "\n" + stdout(data), START, END)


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


def mock_audit_wait(monkeypatch, docs, latest=None):
    calls = []
    monkeypatch.setattr(pre, "ref", lambda branch: HEAD)
    monkeypatch.setattr(pre, "run_doc", lambda run_id: calls.append(run_id) or docs.pop(0))
    monkeypatch.setattr(pre, "discover_run", lambda *args: latest or audit())
    monkeypatch.setattr(pre.time, "sleep", lambda _: None)
    return calls


def test_wait_for_exact_running_audit(monkeypatch):
    running = dict(audit(), status="in_progress", conclusion=None)
    calls = mock_audit_wait(monkeypatch, [running, audit()])
    assert pre.wait_for_discovered_audit(running, HEAD, HEAD) == audit()
    assert calls == [RUN, RUN]


@pytest.mark.parametrize("final,code", [
    (dict(audit(), conclusion="failure"), "RUN_NOT_SUCCESSFUL"),
    (dict(audit(), run_attempt=13), "AUDIT_ATTEMPT_MOVED"),
    (dict(audit(), status="cancelled"), "RUN_NOT_SUCCESSFUL"),
])
def test_wait_for_audit_fails_closed(monkeypatch, final, code):
    running = dict(audit(), status="in_progress", conclusion=None)
    mock_audit_wait(monkeypatch, [running, final])
    with pytest.raises(ValueError, match=code):
        pre.wait_for_discovered_audit(running, HEAD, HEAD)


def test_wait_for_audit_timeout(monkeypatch):
    running = dict(audit(), status="queued", conclusion=None)
    mock_audit_wait(monkeypatch, [running])
    clock = iter([0, 91])
    monkeypatch.setattr(pre.time, "monotonic", lambda: next(clock))
    with pytest.raises(ValueError, match="DISCOVERED_AUDIT_TIMEOUT"):
        pre.wait_for_discovered_audit(running, HEAD, HEAD)


def test_wait_for_audit_never_uses_superseded_run(monkeypatch):
    mock_audit_wait(monkeypatch, [audit()], latest=dict(audit(), id=RUN + 1))
    with pytest.raises(ValueError, match="AUDIT_ATTEMPT_MOVED"):
        pre.wait_for_discovered_audit(audit(), HEAD, HEAD)


def test_wait_for_audit_stops_on_ref_change(monkeypatch):
    mock_audit_wait(monkeypatch, [])
    monkeypatch.setattr(pre, "ref", lambda branch: "b" * 40)
    with pytest.raises(ValueError, match="REF_MOVED_DURING_AUDIT"):
        pre.wait_for_discovered_audit(audit(), HEAD, HEAD)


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



class FakeLogResponse:
    def __init__(self, status, data=b"", location=None):
        self.status = status
        self.data = data
        self.headers = {"Location": location} if location else {}
        self.closed = False

    def getcode(self):
        return self.status

    def read(self, size):
        return self.data[:size]

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def mock_log_opener(monkeypatch, responses):
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            return responses.pop(0)

    monkeypatch.setattr(pre, "build_opener", lambda *args: Opener())
    monkeypatch.setenv("GH_TOKEN", "fake-unit-test-token")
    monkeypatch.setattr(pre.time, "sleep", lambda _: None)
    return calls


def test_audit_log_signed_download_is_unauthenticated(monkeypatch):
    first = FakeLogResponse(302, location="https://test.blob.core.windows.net/log?sig=example")
    second = FakeLogResponse(200, b"actual log")
    calls = mock_log_opener(monkeypatch, [first, second])
    assert pre.download_audit_log(12345678) == "actual log"
    assert calls[0].get_header("Authorization") == "Bearer fake-unit-test-token"
    assert calls[1].get_header("Authorization") is None
    assert first.closed and second.closed


def test_audit_log_rejects_untrusted_redirect(monkeypatch):
    calls = mock_log_opener(monkeypatch, [
        FakeLogResponse(302, location="https://test.blob.core.windows.net.evil.example/log")])
    with pytest.raises(ValueError, match="AUDIT_LOG_REDIRECT_INVALID"):
        pre.download_audit_log(12345678)
    assert len(calls) == 1


def test_audit_log_transient_get_retry_and_safe_http_error(monkeypatch):
    calls = mock_log_opener(monkeypatch, [
        FakeLogResponse(503), FakeLogResponse(403, b"private diagnostic")])
    with pytest.raises(ValueError) as err:
        pre.download_audit_log(12345678)
    assert pre.diagnostic_code(err.value) == "AUDIT_LOG_API_HTTP_403"
    assert len(calls) == 2


def test_audit_log_signed_storage_error_is_distinct(monkeypatch):
    mock_log_opener(monkeypatch, [
        FakeLogResponse(302, location="https://test.blob.core.windows.net/log?sig=example"),
        FakeLogResponse(403, b"private diagnostic")])
    with pytest.raises(ValueError) as err:
        pre.download_audit_log(12345678)
    assert pre.diagnostic_code(err.value) == "AUDIT_LOG_STORAGE_HTTP_403"
