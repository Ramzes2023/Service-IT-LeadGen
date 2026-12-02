"""Read-only authenticated evidence gate for the existing B2B release."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = "Ramzes2023/Service-IT-LeadGen"
BASE = "a928b55bca1467ac91c0c90ded804e54241cb3bc"
ORIGINAL_GATE_MERGE = "2dddfe139b2c219ff359125add1436780181e025"
LOG_FIX_PR = 0  # Pinned after the draft PR is created.
MAX_LOG_BYTES = 8 * 1024 * 1024
CANDIDATE = "38e776b057557b7ca3d6a435ca7a90ebaec68143"
PREFLIGHT = ".github/workflows/serviceit-vps-b2b-production-preflight.yml"
TESTS = ".github/workflows/tests.yml"
PUBLIC_URL = "https://www.b2b-center.ru/search/number/l4699970-4-12-1/"
COMMAND = "SERVICEIT_B2B_RECOVER_4699964"
DEADLINE = 1796220000
CHECKS = (
    "B2BDEP_RECEIVER_RUNNING", "B2BDEP_WRITER_RUNNING",
    "B2BDEP_WRITER_B2B_WRITER_ENABLED", "B2BDEP_WRITER_CUTOVER_AUTHORIZED",
    "B2BDEP_WRITER_POLL_ENABLED", "B2BDEP_WRITER_OLD_GH_WRITERS_DISABLED_ACK",
    "B2BDEP_WRITER_B2B_GH_WRITERS_DISABLED_ACK",
    "B2BDEP_WRITER_IMAGE_ID_VALID", "B2BDEP_WRITER_IMAGE_ID_MATCH",
    "B2BDEP_WRITER_INSTALLED_SOURCE_MATCH", "B2BDEP_WRITER_IMAGE_SOURCE_MATCH",
    "B2BDEP_WRITER_BRIDGE_INSTALLED_MATCH", "B2BDEP_WRITER_BRIDGE_IMAGE_MATCH",
    "B2BDEP_WRITER_ENV_RECONSTRUCTIBLE", "B2BDEP_WRITER_MOSCOW_STRICT",
    "B2BDEP_WRITER_MODE_LIVE", "B2BDEP_WRITER_ROUTERAI",
    "B2BDEP_WRITER_ISOLATION_MATCH", "B2BDEP_WRITER_RUNTIME_MATCH",
    "B2BDEP_WRITER_SECRETS_READONLY", "B2BDEP_PREFLIGHT_DONE",
    "B2BREC_SNAPSHOT_IN_MEMORY_VALID", "B2BREC_PREFLIGHT_PASSED",
)
DIGESTS = (
    "B2BDEP_WRITER_CONTAINER_ID", "B2BDEP_WRITER_IMAGE_ID",
    "B2BDEP_WRITER_SOURCE_SHA256", "B2BDEP_WRITER_IMAGE_SOURCE_SHA256",
    "B2BDEP_WRITER_BRIDGE_SHA256", "B2BREC_PREFLIGHT_FINGERPRINT",
)


class Blocked(RuntimeError):
    pass


def require(ok, code):
    if not ok:
        raise Blocked(code)


def epoch(value):
    require(isinstance(value, str) and value.endswith("Z"), "TIME_INVALID")
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def fresh(now, timestamp):
    require(0 <= now - timestamp <= 900 and now + 300 < DEADLINE,
            "EVIDENCE_STALE_OR_DEADLINE")


def records(log, *, started, completed):
    expected = dict.fromkeys(CHECKS, "YES") | {
        "B2BREC_PG_WRITES": "0", "B2BREC_CRM_WRITES": "0"}
    seen = {}
    for line in log.splitlines():
        # Only actual output records, not echoed source or shell commands.
        match = re.fullmatch(
            r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) "
            r"(B2B(?:DEP|REC)_[A-Z0-9_]+)=([A-Z0-9_]+)", line)
        if not match:
            continue
        stamp, key, value = match.groups()
        if key not in expected and key not in DIGESTS:
            continue
        require(key not in seen and started <= epoch(stamp) <= completed,
                "PREFLIGHT_RECORD_DUPLICATE_OR_TIME_INVALID")
        seen[key] = value
    require(all(seen.get(k) == v for k, v in expected.items()),
            "PREFLIGHT_BOOLEAN_MISSING_OR_FALSE")
    require(all(re.fullmatch(r"[A-F0-9]{64}", seen.get(k, "")) for k in DIGESTS),
            "PREFLIGHT_DIGEST_INVALID")
    require(seen[DIGESTS[2]] == seen[DIGESTS[3]], "IMAGE_SOURCE_DRIFT")
    return [seen[DIGESTS[i]].lower() for i in (0, 1, 2, 4, 5)]


def active_text(parts):
    normalized = " ".join(" ".join(parts).casefold().replace("ё", "е").split())
    title = "crm услуги бренда апельсин"
    # Exact title/number/status/address together in the primary tender block.
    primary = normalized.split("похожие закупки", 1)[0]
    require(title in primary, "PUBLIC_TITLE_INVALID")
    text = primary.rsplit(title, 1)[1][:5000]
    require(re.search(r"закупка\s*№\s*4699964/1(?!\d)", text)
            and re.search(r"подать заявку до\s*:\s*0?2\.12\.2026\s+17:00\s+мск", text)
            and re.search(r"статус\s+идет прием заявок", text)
            and re.search(r"адрес поставки\s*:\s*119049,\s*россия,\s*г\.\s*москва,\s*ул\.\s*коровий вал,\s*д\.\s*5(?!\d)", text),
            "PUBLIC_ACTIVE_OR_LOCATION_UNVERIFIED")


def public_active():
    import httpx
    from leadpilot.serviceit_public_evidence_research import VisibleText, _get, _robots
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        _robots(client, PUBLIC_URL, {"b2b-center.ru"})
        raw = _get(client, PUBLIC_URL, {"b2b-center.ru"})
    parser = VisibleText()
    parser.feed(raw)
    active_text(parser.parts)
    return int(time.time())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_log_response(response):
    require(response.status == 200, "GITHUB_LOG_HTTP_UNCONFIRMED")
    data = response.read(MAX_LOG_BYTES + 1)
    require(0 < len(data) <= MAX_LOG_BYTES, "GITHUB_LOG_SIZE_INVALID")
    return data.decode("utf-8")


def fetch_job_log(path):
    # The GitHub API supplies a short-lived signed storage URL. Only the API
    # receives the token; the second request has no auth header or cookies.
    require(re.fullmatch(r"actions/jobs/[0-9]+/logs", path),
            "GITHUB_LOG_PATH_INVALID")
    token = os.environ.get("GH_TOKEN")
    require(bool(token), "GITHUB_LOG_TOKEN_MISSING")
    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(
        "https://api.github.com/repos/" + REPO + "/" + path,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "serviceit-b2b-proof-gate"})
    try:
        try:
            with opener.open(request, timeout=20) as response:
                return read_log_response(response)
        except urllib.error.HTTPError as error:
            with error:
                require(error.code == 302, "GITHUB_LOG_API_HTTP_UNCONFIRMED")
                location = error.headers.get("Location", "")
            parsed = urllib.parse.urlsplit(location)
            require(parsed.scheme == "https" and bool(parsed.hostname)
                    and parsed.username is None and parsed.password is None
                    and parsed.port in (None, 443) and not parsed.fragment,
                    "GITHUB_LOG_REDIRECT_INVALID")
            storage_request = urllib.request.Request(
                location, headers={"User-Agent": "serviceit-b2b-proof-gate"})
            with opener.open(storage_request, timeout=20) as response:
                return read_log_response(response)
    except Blocked:
        raise
    except Exception:
        # Never disclose a token, signed URL or response body in logs.
        raise Blocked("GITHUB_LOG_DOWNLOAD_UNCONFIRMED") from None


def get(path, *, raw=False):
    if raw:
        return fetch_job_log(path)
    result = subprocess.run(["gh", "api", "repos/" + REPO + "/" + path],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=45, check=False)
    require(result.returncode == 0 and len(result.stdout) <= 8 * 1024 * 1024,
            "GITHUB_READ_UNCONFIRMED")
    return json.loads(result.stdout)


def exact_ci(sha):
    require(re.fullmatch(r"[a-f0-9]{40}", sha), "CI_SHA_INVALID")
    data = get("actions/runs?head_sha=" + sha + "&event=pull_request&per_page=100")
    runs = [r for r in data["workflow_runs"] if r.get("path") == TESTS]
    require(bool(runs), "EXACT_CI_MISSING")
    run = max(runs, key=lambda x: (x["created_at"], x["id"]))
    require(run.get("head_sha") == sha and run.get("event") == "pull_request"
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and run.get("head_repository", {}).get("full_name") == REPO,
            "EXACT_CI_NOT_SUCCESS")
    data = get("actions/runs/" + str(run["id"]) + "/jobs?per_page=100")
    require(data["total_count"] == len(data["jobs"]) >= 20
            and all(j.get("conclusion") == "success" for j in data["jobs"]),
            "EXACT_CI_JOBS_INCOMPLETE")


def collect(event, main):
    comment = event.get("comment", {})
    issue = event.get("issue", {})
    match = re.fullmatch(COMMAND + r" ([0-9]{7,16})", comment.get("body", ""))
    require(match and event.get("action") == "created"
            and event.get("sender", {}).get("login") == "Ramzes2023"
            and comment.get("user", {}).get("login") == "Ramzes2023"
            and issue.get("number") == 314 and not issue.get("pull_request"),
            "EXPLICIT_RELEASE_AUTHORIZATION_MISSING")
    preflight_id = match.group(1)
    require(get("branches/main")["commit"]["sha"] == main, "MAIN_DRIFT")
    rec, gate = get("pulls/693"), get("pulls/696")
    require(rec["head"]["sha"] == CANDIDATE and rec["state"] == "open",
            "RECOVERY_CANDIDATE_DRIFT")
    require(gate.get("merged") is True and gate.get("merge_commit_sha") == ORIGINAL_GATE_MERGE
            and gate["base"]["ref"] == "main", "ORIGINAL_CONTROLLER_MERGE_DRIFT")
    head = gate["head"]["sha"]
    parents = get("git/commits/" + ORIGINAL_GATE_MERGE)["parents"]
    require([p["sha"] for p in parents] == [BASE, head], "ORIGINAL_MERGED_BASE_OR_HEAD_DRIFT")
    require(LOG_FIX_PR > 0, "LOG_FIX_PR_UNPINNED")
    fix = get("pulls/" + str(LOG_FIX_PR))
    require(fix.get("merged") is True and fix.get("merge_commit_sha") == main
            and fix["base"]["ref"] == "main"
            and fix["head"]["repo"]["full_name"] == REPO,
            "CONTROLLER_NOT_EXACT_MERGED_HEAD")
    fix_head = fix["head"]["sha"]
    parents = get("git/commits/" + main)["parents"]
    require([p["sha"] for p in parents] == [ORIGINAL_GATE_MERGE, fix_head],
            "MERGED_BASE_OR_HEAD_DRIFT")
    exact_ci(CANDIDATE)
    exact_ci(head)
    exact_ci(fix_head)
    run = get("actions/runs/" + preflight_id)
    require(run.get("path") == PREFLIGHT and run.get("event") == "issue_comment"
            and run.get("head_sha") == main
            and run.get("actor", {}).get("login") == "Ramzes2023"
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and run.get("head_repository", {}).get("full_name") == REPO,
            "PREFLIGHT_RUN_NOT_EXACT_SUCCESS")
    data = get("actions/runs/" + preflight_id + "/jobs?per_page=100")
    require(data["total_count"] == len(data["jobs"]) == 1, "PREFLIGHT_JOBS_INVALID")
    job = data["jobs"][0]
    require(job.get("name") == "preflight" and job.get("conclusion") == "success",
            "PREFLIGHT_JOB_NOT_SUCCESS")
    start, end = epoch(job["started_at"]), epoch(job["completed_at"])
    fresh(int(time.time()), end)
    values = records(get("actions/jobs/" + str(job["id"]) + "/logs", raw=True),
                     started=start, completed=end)
    active_at = public_active()
    fresh(int(time.time()), end)
    fresh(int(time.time()), active_at)
    require(get("branches/main")["commit"]["sha"] == main, "MAIN_DRIFT")
    return [preflight_id, str(end), str(active_at), values[0],
            "sha256:" + values[1], *values[2:]]


def main():
    try:
        require(os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "RERUN_BLOCKED")
        sha = os.environ["GITHUB_SHA"]
        require(re.fullmatch(r"[a-f0-9]{40}", sha), "MAIN_SHA_INVALID")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        lines = collect(event, sha)
        path = Path(os.environ["RUNNER_TEMP"]) / "b2b-recovery-proof"
        with path.open("x", encoding="ascii") as output:
            output.write("\n".join(lines) + "\n")
        print("B2BREC_AUTHENTIC_PROOF=YES")
    except Blocked as exc:
        print("B2BREC_PROOF_BLOCKED=" + str(exc))
        raise SystemExit(2) from None
    except Exception:
        print("B2BREC_PROOF_BLOCKED=UNCONFIRMED")
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
