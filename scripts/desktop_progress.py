"""Read-only, per-job Portal snapshots for DSH. No refresh, submission or journal writes."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection, HTTPException

_LIMIT = 16 * 1024 * 1024
_WORKERS = 4
_STATUS = {"uploading", "queued", "confirming", "collecting", "running", "judging", "agent_done",
           "done", "partial", "failed", "aborted", "error"}
_PHASE = {"upload", "queued", "confirm", "active", "complete", "unconfirmed", "ambiguous", "rejected"}
_STATE = {"pending", "submitted", "collecting", "collected", "excluded", "engineering_failed"}
_CHANGE = {"initial", "status", "attempt", "event", "tool_calls", "model_calls", "tokens_total", "log"}


def _choice(value, allowed: set[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _number(value, *, decimal: bool = False) -> int | float | None:
    if (type(value) is int or (decimal and type(value) is float)) and 0 <= value < 2**63:
        return value
    return None


def _cell(arm: int, row: dict, plan: dict) -> dict:
    ordinal = _number(row["rep"])
    if not ordinal:
        raise ValueError
    # Batch rounds have one local ordinal per (task, repeat). Other rounds
    # may cover a whole suite, so do not invent a task or a completion count.
    if plan.get("batch"):
        repeats = plan["repeats"]
        task, index = divmod(ordinal - 1, len(repeats))
        task, rep = task + 1, _number(repeats[index])
    else:
        task, rep = (1 if len(plan.get("tasks", [])) == 1 else None), ordinal
    live = row.get("live") or {}
    return {
        "arm": arm, "task": task, "rep": rep, "evaluation_id": _number(row.get("evaluation_id")) or None,
        "registration_id": _number(row.get("registration_id")) or None,
        "phase": _choice(row.get("phase"), _PHASE), "status": _choice(row.get("status"), _STATUS),
        "state": _choice(row.get("state"), _STATE), "seconds": _number(row.get("seconds"), decimal=True),
        "checked_at": _number(live.get("checked_at", row.get("synced_at")), decimal=True),
        "progress_at": _number(row.get("progress_at"), decimal=True), "change": _choice(live.get("change"), _CHANGE),
        "incomplete": live.get("incomplete") is True or bool(row.get("events_error")),
        **{k: _number(live.get(k)) for k in ("model_calls", "tool_calls", "tokens_total", "log_bytes")},
    }


def _project(job: dict, expected: str) -> dict:
    if job.get("id") != expected:
        return {"error": "job_mismatch"}
    plan = job.get("experiment") or {}
    if job.get("can_download_logs") is not True or job.get("formal") or plan.get("formal") is not False:
        return {"error": "unsupported_job"}
    digest = plan.get("digest")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return {"error": "invalid_plan"}
    cells = []
    for arm in job["arms"]:
        index = _number(arm["index"])
        if index is None:
            raise ValueError
        cells.extend(_cell(index, row, plan) for row in arm["rounds"])
    progress = job.get("progress") or {}
    diagnosis = job.get("diagnosis") or {}
    return {
        "plan": digest, "status": _choice(job.get("status"), _STATUS),
        "finished": bool(_number(job.get("finished_at"), decimal=True)),
        "analysis": _choice(diagnosis.get("status"), {"waiting", "running", "ready", "failed", "skipped"}),
        "done": _number(progress.get("done")), "total": _number(progress.get("total")),
        "can_sync": job.get("can_sync") is True, "cells": cells,
    }


def _read(job_id: str) -> dict:
    # Direct loopback connection. No cookies, HTTP proxies or redirect handling.
    try:
        with closing(HTTPConnection("127.0.0.1", 8765, timeout=5)) as conn:
            conn.request("GET", "/api/jobs/" + job_id)
            response = conn.getresponse()
            if response.status == 404:
                return {"error": "job_not_visible"}
            if response.status != 200:
                return {"error": "portal_http_error"}
            data = response.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            return {"error": "oversize_response"}
        return _project(json.loads(data), job_id)
    except (OSError, HTTPException):
        return {"error": "portal_unavailable"}
    except (ValueError, TypeError, AttributeError, LookupError, ArithmeticError, RecursionError):
        return {"error": "invalid_snapshot"}


def snapshot(jobs: list[str]) -> dict[str, dict]:
    """Poll each unique A once. A missing or malformed receipt never authorizes resubmission."""
    if not isinstance(jobs, list) or any(not isinstance(a, str) or not re.fullmatch("[0-9a-f]{32}", a)
                                         for a in jobs):
        raise ValueError("invalid_job")
    unique = list(dict.fromkeys(jobs))
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        return dict(zip(unique, pool.map(_read, unique), strict=True))
