#!/usr/bin/env python3
"""Read-only rehearsal of the classifier release plan using authenticated Actions evidence.

No SSH, production credentials, Docker, artifact delivery or release authorization.
The rehearsal run ID deliberately cannot be reused as a production release ID.
"""
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "classifier_plan", ROOT / "deploy/serviceit-vps-b2b-classifier-plan.py")
plan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(plan)

REPO = "Ramzes2023/Service-IT-LeadGen"
OWNER = "Ramzes2023"
BRANCH = "backup/b2b-dec02-explicit-it-classifier"
AUDIT = (428614648, ".github/workflows/serviceit-vps-b2b-exact-receipt-readonly.yml")
CI = (
    (402288108, ".github/workflows/tests.yml", 20, {"unit-tests", "apps-script-free-ingest"}),
    (410416778, ".github/workflows/serviceit-vps-postgres-tests.yml", 3,
     {"nonroot-image-smoke", "real-postgres-queue-integration"}),
)
PROOFS = {
    "B2B_EXACT_CRM_WRITES": "0",
    "B2B_EXACT_PG_WRITES": "0",
    "B2B_EXACT_WRITER_CRM_WRITES": "0",
    "B2B_EXACT_DUPLICATE_CONTROL": "YES",
    "B2B_CLASSIFIER_ACTIVATION_LOCK_METADATA": "YES",
}
SOURCE = "leadpilot/b2b_email_opportunity_bridge.py"
BACKUP = "ops/serviceit_vps_pg_backup.py"


class GateError(ValueError):
    pass


SAFE_GATE_CODES = frozenset({
    "AMBIGUOUS_AUDIT_JOB",
    "ATTESTATION_MISSING",
    "AUDIT_ACTOR_MISMATCH",
    "AUDIT_LOG_TIME_MISMATCH",
    "AUDIT_LOG_REDIRECT_INVALID",
    "AUDIT_LOG_TOKEN_MISSING",
    "AUDIT_LOG_NETWORK_FAILED",
    "AUDIT_LOG_UNEXPECTED_STATUS",
    "AUDIT_NOT_FOUND",
    "AUDIT_STEPS_MISSING",
    "AUDIT_WRITE_OR_DUPLICATE_GATE",
    "CANDIDATE_EQUALS_MAIN",
    "CANDIDATE_MOVED",
    "CI_ATTEMPT_MOVED",
    "DISCOVERED_AUDIT_TIMEOUT",
    "AUDIT_ATTEMPT_MOVED",
    "REF_MOVED_DURING_AUDIT",
    "DISCOVERED_CI_FAILED",
    "DISCOVERED_CI_TIMEOUT",
    "DUPLICATE_ATTESTATION",
    "INCOMPLETE_JOB_LIST",
    "INPUT_SIZE_INVALID",
    "INVALID_RUN_ID",
    "INVALID_SHA",
    "JOB_NOT_SUCCESSFUL",
    "PLAN_BINDING_MISMATCH",
    "POSTGRES_RUN_ID",
    "REF_MOVED_DURING_CI",
    "REF_OR_AUDIT_MOVED",
    "REHEARSAL_SCOPE_INVALID",
    "REQUIRED_JOB_MISSING",
    "RUN_DISCOVERY_INVALID",
    "RUN_NOT_SUCCESSFUL",
    "RUN_PROVENANCE_MISMATCH",
    "STALE_AUDIT",
    "WRONG_WORKFLOW",
})


# Only fixed status values may appear in diagnostics. Never emit signed URLs,
# request headers, response bodies, or exception messages.
LOG_HTTP_CODES = frozenset(
    f"AUDIT_LOG_{stage}_HTTP_{status}"
    for stage in ("API", "STORAGE")
    for status in (400, 401, 403, 404, 410, 429, 500, 502, 503, 504)
)
LOG_LIMIT = 2_000_000


def need(ok, code):
    if not ok:
        raise GateError(code)


def diagnostic_code(exc):
    # Only emit fixed local codes; never print exception text, URLs, or payloads.
    if isinstance(exc, GateError) and len(exc.args) == 1:
        code = exc.args[0]
        if isinstance(code, str) and code in (SAFE_GATE_CODES | LOG_HTTP_CODES):
            return code
    if isinstance(exc, subprocess.TimeoutExpired):
        return "COMMAND_TIMEOUT"
    if isinstance(exc, subprocess.CalledProcessError):
        return "COMMAND_FAILED"
    if isinstance(exc, json.JSONDecodeError):
        return "INVALID_JSON"
    if isinstance(exc, ValueError):
        return "VALIDATION_FAILED"
    return "UNCLASSIFIED_FAILURE"


def stage(name):
    print("B2B_CLASSIFIER_REHEARSAL_STAGE=" + name, flush=True)


def number(value):
    need(isinstance(value, str) and re.fullmatch(r"[0-9]{7,16}", value), "INVALID_RUN_ID")
    return int(value)


def sha(value):
    need(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value), "INVALID_SHA")
    return value


def epoch(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def validate_run(doc, run_id, workflow, head, branch, event):
    need(doc.get("id") == run_id and doc.get("workflow_id") == workflow[0]
         and doc.get("path") == workflow[1], "WRONG_WORKFLOW")
    need(doc.get("repository", {}).get("full_name") == REPO
         and doc.get("head_repository", {}).get("full_name") == REPO
         and doc.get("head_sha") == head and doc.get("head_branch") == branch
         and doc.get("event") == event, "RUN_PROVENANCE_MISMATCH")
    need(doc.get("status") == "completed" and doc.get("conclusion") == "success"
         and type(doc.get("run_attempt")) is int and doc["run_attempt"] > 0,
         "RUN_NOT_SUCCESSFUL")
    if event == "issue_comment":
        need(doc.get("actor", {}).get("login") == OWNER
             and doc.get("triggering_actor", {}).get("login") == OWNER, "AUDIT_ACTOR_MISMATCH")
    return doc["run_attempt"]


def validate_jobs(doc, run_id, attempt, head, minimum, names):
    jobs = doc.get("jobs", [])
    need(isinstance(jobs, list) and doc.get("total_count") == len(jobs)
         and minimum <= len(jobs) <= 100, "INCOMPLETE_JOB_LIST")
    need(len({j.get("id") for j in jobs}) == len(jobs)
         and names <= {j.get("name") for j in jobs}, "REQUIRED_JOB_MISSING")
    for j in jobs:
        need(type(j.get("id")) is int and j["id"] > 0 and j.get("run_id") == run_id
             and j.get("run_attempt") == attempt and j.get("head_sha") == head
             and j.get("status") == "completed" and j.get("conclusion") == "success",
             "JOB_NOT_SUCCESSFUL")
    return jobs


def extract_status(log, started, completed):
    expected = set(plan.REQUIRED) | set(PROOFS)
    values = {}
    for line in log.splitlines():
        # Actual timestamped stdout only. Shell command echo contains ANSI escapes
        # and must never be treated as an attestation.
        match = re.fullmatch(r"(\S+) ([A-Z0-9_]+)=(\S+)", line)
        if not match or match[2] not in expected:
            continue
        stamp, key, value = match.groups()
        need(started <= epoch(stamp) <= completed, "AUDIT_LOG_TIME_MISMATCH")
        need(key not in values, "DUPLICATE_ATTESTATION")
        values[key] = value
    need(set(values) == expected, "ATTESTATION_MISSING")
    need(all(values[k] == v for k, v in PROOFS.items()), "AUDIT_WRITE_OR_DUPLICATE_GATE")
    status = "\n".join(f"{k}={values[k]}" for k in plan.REQUIRED)
    plan.parse_status(status)
    return status


def command(args, limit=2_000_000):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, check=True, timeout=60)
    need(0 < len(result.stdout) <= limit, "INPUT_SIZE_INVALID")
    return result.stdout


def api(path, raw=False):
    args = ["gh", "api", f"repos/{REPO}/{path}"]
    if raw:
        args += ["-H", "Accept: application/vnd.github.raw+json"]
    data = command(args)
    return data if raw else json.loads(data)


class NoLogRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def log_get(opener, request, stage):
    # Only read-only GETs, at most two attempts for transient failures.
    for attempt in range(2):
        try:
            response = opener.open(request, timeout=30)
        except HTTPError as exc:
            response = exc
        except (URLError, TimeoutError, OSError):
            if attempt == 0:
                time.sleep(2)
                continue
            raise GateError("AUDIT_LOG_NETWORK_FAILED") from None
        status = response.getcode()
        if status in (429, 500, 502, 503, 504) and attempt == 0:
            response.close()
            time.sleep(2)
            continue
        if status == 200 or (stage == "API" and status == 302):
            return response
        response.close()
        code = f"AUDIT_LOG_{stage}_HTTP_{status}"
        raise GateError(code if code in LOG_HTTP_CODES else "AUDIT_LOG_UNEXPECTED_STATUS")
    raise GateError("AUDIT_LOG_NETWORK_FAILED")


def read_log_response(response):
    with response:
        data = response.read(LOG_LIMIT + 1)
    need(0 < len(data) <= LOG_LIMIT, "INPUT_SIZE_INVALID")
    return data.decode("utf-8")


def download_audit_log(job_id):
    # The GitHub REST job-log endpoint may return a short-lived signed URL.
    # Do not let HTTP clients carry the repository token across that redirect.
    job_id = number(str(job_id))
    token = os.environ.get("GH_TOKEN")
    need(bool(token), "AUDIT_LOG_TOKEN_MISSING")
    opener = build_opener(NoLogRedirect())
    endpoint = f"https://api.github.com/repos/{REPO}/actions/jobs/{job_id}/logs"
    response = log_get(opener, Request(endpoint, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "serviceit-b2b-readonly-rehearsal",
    }), "API")
    if response.getcode() == 200:
        return read_log_response(response)
    with response:
        location = response.headers.get("Location", "")
    try:
        dest = urlsplit(location)
        host = dest.hostname or ""
        allowed = (dest.scheme == "https" and dest.username is None
                   and dest.password is None and dest.port in (None, 443)
                   and (host.endswith(".blob.core.windows.net")
                        or host.endswith(".actions.githubusercontent.com")
                        or host == "actions.githubusercontent.com"))
    except ValueError:
        allowed = False
    need(allowed, "AUDIT_LOG_REDIRECT_INVALID")
    # New request, no Authorization, no cookies, no further redirects.
    signed = log_get(opener, Request(location, headers={
        "User-Agent": "serviceit-b2b-readonly-rehearsal",
    }), "STORAGE")
    return read_log_response(signed)


def ref(branch):
    return sha(api("git/ref/heads/" + branch)["object"]["sha"])


def run_doc(run_id):
    return api(f"actions/runs/{run_id}")


def jobs_doc(run_id, attempt):
    return api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")


def discover_run(workflow, head, branch, event):
    """Select the most recently updated matching run; never fall back past a failure."""
    query = urlencode({"head_sha": head, "branch": branch, "event": event, "per_page": 20})
    doc = api(f"actions/workflows/{workflow[0]}/runs?{query}")
    runs = doc.get("workflow_runs")
    need(isinstance(runs, list), "RUN_DISCOVERY_INVALID")
    matches = [r for r in runs if r.get("head_sha") == head
               and r.get("head_branch") == branch and r.get("event") == event
               and r.get("workflow_id") == workflow[0]]
    if not matches:
        return None
    return max(matches, key=lambda r: (epoch(r["updated_at"]), number(str(r["id"]))))


def discover_ci(head):
    # This is a separate read-only workflow, not a job inside either CI run.
    # A failed run cannot be silently replaced with an older successful one.
    deadline = time.monotonic() + 480
    while True:
        docs = [discover_run(w, head, BRANCH, "push") for w in CI]
        for doc in docs:
            if doc and doc.get("status") == "completed":
                need(doc.get("conclusion") == "success", "DISCOVERED_CI_FAILED")
        if all(doc and doc.get("status") == "completed" for doc in docs):
            return [number(str(doc["id"])) for doc in docs]
        need(time.monotonic() < deadline, "DISCOVERED_CI_TIMEOUT")
        time.sleep(10)


def wait_for_discovered_audit(selected, old, head):
    """Wait briefly for the exact latest audit; never fall back to an older run."""
    audit_id = number(str(selected["id"]))
    selected_attempt = selected.get("run_attempt")
    need(type(selected_attempt) is int and selected_attempt > 0, "AUDIT_ATTEMPT_MOVED")
    deadline = time.monotonic() + 90
    while True:
        need(ref("main") == old and ref(BRANCH) == head, "REF_MOVED_DURING_AUDIT")
        doc = run_doc(audit_id)
        need(doc.get("id") == audit_id and doc.get("run_attempt") == selected_attempt,
             "AUDIT_ATTEMPT_MOVED")
        if doc.get("status") == "completed":
            # The existing strict provenance and freshness gates still run next.
            # A failure is never replaced with an earlier success.
            validate_run(doc, audit_id, AUDIT, old, "main", "issue_comment")
            latest = discover_run(AUDIT, old, "main", "issue_comment")
            need(latest is not None and latest.get("id") == audit_id
                 and latest.get("run_attempt") == selected_attempt, "AUDIT_ATTEMPT_MOVED")
            return doc
        need(doc.get("status") in ("queued", "in_progress"), "RUN_NOT_SUCCESSFUL")
        need(time.monotonic() < deadline, "DISCOVERED_AUDIT_TIMEOUT")
        time.sleep(5)


def main():
    stage("SCOPE")
    head = sha(os.environ["GITHUB_SHA"])
    run_id = number(os.environ["GITHUB_RUN_ID"])
    event = os.environ.get("GITHUB_EVENT_NAME")
    need(os.environ.get("GITHUB_REPOSITORY") == REPO
         and os.environ.get("GITHUB_REF") == "refs/heads/" + BRANCH
         and event in ("workflow_dispatch", "push")
         and os.environ.get("GITHUB_ACTOR") == OWNER, "REHEARSAL_SCOPE_INVALID")
    need(command(["git", "rev-parse", "HEAD"]).decode().strip() == head
         and ref(BRANCH) == head, "CANDIDATE_MOVED")
    old = ref("main")
    need(old != head, "CANDIDATE_EQUALS_MAIN")
    if event == "push":
        stage("CI_DISCOVERY")
        ci_ids = discover_ci(head)
        need(ref("main") == old and ref(BRANCH) == head, "REF_MOVED_DURING_CI")
        stage("AUDIT_DISCOVERY")
        selected = discover_run(AUDIT, old, "main", "issue_comment")
        need(selected is not None, "AUDIT_NOT_FOUND")
        audit_id = number(str(selected["id"]))
        audit = wait_for_discovered_audit(selected, old, head)
    else:
        ci_ids = [number(os.environ[k]) for k in ("TESTS_RUN_ID", "POSTGRES_RUN_ID")]
        audit_id = number(os.environ["AUDIT_RUN_ID"])
        audit = run_doc(audit_id)
    stage("AUDIT_PROVENANCE")
    attempt = validate_run(audit, audit_id, AUDIT, old, "main", "issue_comment")
    jobs = validate_jobs(jobs_doc(audit_id, attempt), audit_id, attempt, old, 1, {"audit"})
    need(len(jobs) == 1, "AMBIGUOUS_AUDIT_JOB")
    job = jobs[0]
    steps = {s.get("name") for s in job.get("steps", [])
             if s.get("status") == "completed" and s.get("conclusion") == "success"}
    need({"Read exact V11 blockers and recent CRM without writes",
          "Read exact installed B2B classifier fingerprints (no writes)",
          "Observe existing B2B activation lock metadata (no writes)"} <= steps,
         "AUDIT_STEPS_MISSING")
    started, completed = epoch(job["started_at"]), epoch(job["completed_at"])
    now = time.time()
    need(0 <= now - started <= 900 and started <= completed <= now, "STALE_AUDIT")
    stage("AUDIT_LOG_DOWNLOAD")
    log = download_audit_log(job["id"])
    stage("AUDIT_ATTESTATIONS")
    status = extract_status(log, started, completed)
    stage("CI_PROVENANCE")
    validated_ci = []
    for ci_id, workflow in zip(ci_ids, CI):
        ci_attempt = validate_run(run_doc(ci_id), ci_id, workflow, head, BRANCH, "push")
        validate_jobs(jobs_doc(ci_id, ci_attempt), ci_id, ci_attempt, head,
                      workflow[2], workflow[3])
        validated_ci.append((ci_id, ci_attempt, workflow))
    # Bind the original bytes to the immutable audited main revision, not the
    # candidate checkout or a mutable remote branch.
    stage("SOURCE_BYTES")
    original = api(f"contents/{SOURCE}?ref={old}", raw=True)
    candidate = command(["git", "show", f"{head}:{SOURCE}"], 190000)
    backup = command(["git", "show", f"{head}:{BACKUP}"], 100000)
    stage("PLAN_BUILD")
    result = plan.build_plan(status, str(run_id), head, int(started),
                             original, candidate, backup)
    stage("FINAL_REVALIDATION")
    need(ref("main") == old and ref(BRANCH) == head
         and validate_run(run_doc(audit_id), audit_id, AUDIT, old, "main", "issue_comment") == attempt,
         "REF_OR_AUDIT_MOVED")
    for ci_id, ci_attempt, workflow in validated_ci:
        need(validate_run(run_doc(ci_id), ci_id, workflow, head, BRANCH, "push") == ci_attempt,
             "CI_ATTEMPT_MOVED")
    need(0 <= time.time() - started <= 900, "STALE_AUDIT")
    # Do not publish a release plan or any container IDs from this rehearsal.
    need(result["head_sha"] == head, "PLAN_BINDING_MISMATCH")
    print("B2B_CLASSIFIER_PLAN_REHEARSAL=YES")
    print("B2B_CLASSIFIER_PRODUCTION_RELEASE_AUTHORIZED=NO")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # No raw exception, API responses, logs, or environment contents.
        print("B2B_CLASSIFIER_REHEARSAL_BLOCKER=" + diagnostic_code(exc), flush=True)
        print("B2B_CLASSIFIER_PLAN_REHEARSAL=NO")
        raise SystemExit(2) from None
