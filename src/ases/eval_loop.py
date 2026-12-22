"""Read-only Desktop companion for one paired Eval experiment. No submission or deployment."""

import argparse
import hashlib
import json
import re
import secrets
import time
from http.client import HTTPConnection, HTTPException
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile, ZipFile

from ases import eval_share

ROOT = Path("runs/desktop-loop")
ZIP = "ases-diagnostics.zip"
TEXT = "ases-diagnostics.txt"
_LIMIT = 16 * 1024 * 1024


class Blocked(Exception):
    """Only fixed local reason codes may be printed to the Desktop agent."""


class PendingRequest(Blocked):
    """A preview ID may not be visible until packaging commits the submission."""


def _get(path: str) -> bytes:
    # Fixed loopback, no environment proxy, credentials or redirects.
    connection = HTTPConnection("127.0.0.1", 8765, timeout=15)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status == 404 and path.startswith("/api/jobs/"):
            raise PendingRequest("job_not_visible")
        if response.status != 200:
            raise Blocked("portal_http_" + str(response.status))
        data = response.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise Blocked("oversize_response")
        return data
    finally:
        connection.close()


def _progress(job: dict, job_id: str, expected: str | None) -> str:
    plan = job.get("experiment") or {}
    if (job.get("id") != job_id or job.get("can_download_logs") is not True
            or plan.get("key") != "smoke" or plan.get("formal") is not False or plan.get("batch")
            or plan.get("attempts") != 2 or plan.get("repeats") != [1] or len(plan.get("tasks", [])) != 1):
        raise Blocked("not_local_single_pair")
    if not re.fullmatch("[0-9a-f]{64}", plan.get("digest", "")) or expected and plan["digest"] != expected:
        raise Blocked("plan_mismatch")
    if not job.get("finished_at"):
        status = job.get("status")
        return status if status in ("queued", "uploading", "confirming", "judging", "collecting") else "running"
    review = job.get("diagnosis") or {}
    state = review.get("status")
    if state in ("waiting", "running"):
        return "analysis_" + state
    if state != "ready" or not (review.get("performance") or {}).get("panels"):
        raise Blocked("no_completed_diagnosis")
    return "ready"


def _live(job: dict) -> dict:
    counters = {}
    configs = job["experiment"].get("arms", [])
    for arm in job.get("arms", []):
        index = arm.get("index")
        if type(index) is not int or not 0 <= index < len(configs) or len(arm.get("rounds", [])) != 1:
            continue
        live = arm["rounds"][0].get("live") or {}
        role = "opencode" if configs[index]["opencode"] == "native" else "ases"
        counters[role] = {k: n for k in ("model_calls", "tool_calls", "tokens_total", "log_bytes")
                          if type(n := live.get(k)) is int and 0 <= n <= 10**15}
    return counters


def _poll(job_id: str, expected: str | None, wait: int) -> dict:
    deadline = time.monotonic() + wait
    misses = 0
    while True:
        try:
            job = json.loads(_get(f"/api/jobs/{job_id}"))
        except (PendingRequest, ConnectionError, TimeoutError, HTTPException) as error:
            misses += 1
            if not wait or misses > 3:
                raise Blocked("portal_unavailable_resume_same_id") from None
            phase = "awaiting_submission" if isinstance(error, PendingRequest) else "reconnecting"
            live = {}
        else:
            misses = 0
            phase = _progress(job, job_id, expected)
            if phase == "ready":
                return job
            live = _live(job)
        remaining = deadline - time.monotonic()
        print(json.dumps({"state": "WAIT", "phase": phase, "live": live}), flush=True)
        if remaining <= 0:
            raise Blocked("wait_expired_resume_same_id")
        time.sleep(min(30, remaining))


def _write(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        output.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _record(job_id: str, plan: str, data: bytes) -> bytes:
    return json.dumps({"job": job_id, "plan": plan, "sha256": hashlib.sha256(data).hexdigest()}).encode()


def _metrics(data: bytes) -> dict:
    with ZipFile(BytesIO(data)) as archive:
        if archive.namelist() != ["report.md", "iteration.md", "metrics.json"]:
            raise Blocked("unexpected_archive")
        if archive.getinfo("metrics.json").file_size > _LIMIT:
            raise Blocked("oversize_metrics")
        metrics = json.loads(archive.read("metrics.json"))
    if metrics.get("schema") != 1 or len(metrics["cases"]) != 1:
        raise Blocked("unexpected_metrics")
    return metrics


def _measure(metrics: dict) -> dict:
    """Treat a successful platform grade and a clean execution as separate checks."""
    if metrics["source"] != "model":
        raise Blocked("local_model_analysis_required")
    rows = metrics["cases"][0]["rows"]
    if len(rows) != 2 or {r["native"] for r in rows} != {False, True}:
        raise Blocked("incomplete_pair")
    for row in rows:
        if (row["has_trace"] is not True or row["verified"] is not True
                or row["window"] != (1_000_000 if row["native"] else 200_000)
                or row["exit"] != 0 or row["rejected"] != 0 or row["unmetered"] != 0
                or type(row["passed"]) is not bool or any(row[k] is not False for k in (
                    "simulated", "failed", "exhausted", "grades_conflict", "verdict_conflict"))):
            raise Blocked("unverified_pair")
    arm = next(r for r in rows if r["native"] is False)
    scores = arm["scores"]
    if (arm["passed"] is not True or set(scores) != {"f2p", "p2p"}
            or not all(passed == total > 0 for passed, total in scores.values())):
        raise Blocked("quality_gate")
    if any(type(arm[k]) not in (int, float) or not 0 < arm[k] <= 10**15
           for k in ("program_s", "uncached", "total")):
        raise Blocked("missing_usage")
    return {k: arm[k] for k in ("scores", "program_s", "uncached", "total", "reasoning_cutoffs", "reasoning_wait_ms")}


def collect(job_id: str, *, plan: str | None = None, baseline: str | None = None,
            wait: int = 0, probe: bool = False) -> dict:
    if any(not re.fullmatch("[a-f0-9]{32}", key) for key in (job_id, baseline) if key is not None):
        raise Blocked("invalid_job_id")
    if baseline == job_id:
        raise Blocked("same_job")
    if not probe and not plan:
        raise Blocked("launch_digest_required")
    job = _poll(job_id, plan, wait)
    digest = job["experiment"]["digest"]
    data = _get(f"/api/eval/jobs/{job_id}/diagnostics.zip")
    # Reject stale, substituted or raw downloads. Rebuild solely from the local allowlist.
    if data != eval_share.archive(job["diagnosis"]):
        raise Blocked("archive_mismatch")
    metrics = _metrics(data)
    brief = eval_share.brief(job["diagnosis"])
    sizes = {"zip_bytes": len(data), "text_bytes": len(brief)}
    folder = ROOT / ("probe" if probe else "runs") / job_id
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / ZIP, data)
    _write(folder / TEXT, brief)
    if probe:
        arms = [r for r in metrics["cases"][0]["rows"] if r["native"] is False]
        if len(arms) != 1:
            raise Blocked("missing_ases_row")
        arm = arms[0]
        expected = {k: arm[k] for k in ("scores", "program_s", "uncached")}
        expected["nonce"] = secrets.token_hex(12)
        return {"state": "PROBE_OK", "source": metrics["source"], "expected": expected, **sizes}
    if job["status"] != "done":
        raise Blocked("incomplete_job")
    current = _measure(metrics)
    _write(folder / "local.json", _record(job_id, digest, data))
    if not baseline:
        return {"state": "READY", "ases": current, **sizes}
    previous = ROOT / "runs" / baseline
    saved = (previous / ZIP).read_bytes()
    if (previous / "local.json").read_bytes() != _record(baseline, digest, saved):
        raise Blocked("baseline_or_plan_changed")
    before = _measure(_metrics(saved))
    if before["scores"] != current["scores"]:
        raise Blocked("test_counts_changed")
    speed = current["program_s"] / before["program_s"]
    tokens = current["uncached"] / before["uncached"]
    met = speed <= .85 and tokens <= 1
    return {"state": "TARGET_MET" if met else "TARGET_MISSED", "before": before, "after": current,
            "program_ratio": round(speed, 4), "uncached_ratio": round(tokens, 4), **sizes}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", help="32-digit local request ID")
    parser.add_argument("--plan", help="expected plan digest from the launch button")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", help="previously collected local job ID")
    mode.add_argument("--probe", action="store_true", help="test sharing with a historical report only")
    parser.add_argument("--wait", type=int, default=0, help="seconds to poll the same job (0 to 10800)")
    args = parser.parse_args()
    try:
        if not 0 <= args.wait <= 10800:
            raise Blocked("invalid_wait")
        result = collect(args.job, plan=args.plan, baseline=args.baseline, wait=args.wait, probe=args.probe)
    except Blocked as exc:
        result = {"state": "BLOCKED", "reason": str(exc)}
    except (OSError, HTTPException, BadZipFile, ValueError, KeyError, TypeError, AttributeError, IndexError):
        result = {"state": "BLOCKED", "reason": "check_local_portal_or_snapshot"}
    print(json.dumps(result, allow_nan=False))
    return 2 if result["state"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
