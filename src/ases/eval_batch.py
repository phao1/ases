"""Project durable platform rounds and trace receipts into per-answer batch progress."""

from __future__ import annotations

from collections import Counter
from statistics import median

from ases import eval_metrics, eval_observability

_TERMINAL = ("collected", "excluded", "engineering_failed")


def position(plan: dict, ordinal: int) -> tuple[int, int]:
    """SQLite rounds.rep is a stable local route. Platform repetitions reset for each task."""
    task, repeat = divmod(ordinal - 1, len(plan["repeats"]))
    return task, plan["repeats"][repeat]


def _state(row: dict, matched: bool, check: dict) -> tuple[str, str]:
    phase = row["phase"]
    if phase in ("queued", "upload"):
        return "pending", ""
    if phase in ("confirm", "active"):
        return "submitted", ""
    if phase in ("unconfirmed", "ambiguous", "rejected"):
        delivery = row["delivery"]
        if delivery.get("guard_rejected"):
            return "engineering_failed", "missing_cli_package"
        return "engineering_failed", "upload_failed" if delivery.get("blocked") else phase
    if any(read.get("pending") for read in row["reads"]):
        return "collecting", ""
    if row["runner_fault"]:
        return "excluded", "runner_fallback" if row["delivery"].get("local_binary") else row["runner_fault"]
    if row["status"] != "done":
        return "engineering_failed", "run_incomplete"
    if row["events_error"]:
        return "excluded", "events_unavailable"
    if not matched:
        return "excluded", "attempt_mismatch" if row["attempts"] else "missing_attempt"
    if len(row["reads"]) != 1:
        return "excluded", "invalid_id"
    read = row["reads"][0]
    if read["code"] != "parsed":
        return "excluded", read["code"]
    if check["patch"] != "nonempty":
        return "excluded", "empty_patch" if check["patch"] == "empty" else "missing_patch"
    if check["simulated"]:
        return "excluded", "simulated"
    if "unmetered" in check["window_issues"]:
        return "excluded", "unmetered"
    if not check["window_ok"]:
        return "excluded", "window_mismatch"
    if not check["agent_ok"]:
        return "excluded", "execution_failed"
    if not check["verified"]:
        return "excluded", "ungraded"
    return "collected", ""


def assess(plan: dict, arm: dict, traces: dict) -> list[dict]:
    """Attach one decision to each round. Arm totals and paired estimates share that decision."""
    for row in arm["rounds"]:
        index, repeat = position(plan, row["rep"])
        row.update(task=plan["tasks"][index], repeat_index=repeat)
    matches = eval_metrics.matching_attempts(plan, arm)
    valid = []
    for row in arm["rounds"]:
        run = row["run"]
        current = matches.get((row["task"], row["repeat_index"]))
        attempt = current[1] if current else {}
        aid = eval_observability.attempt_id(attempt)
        trace = traces.get((row["rep"], aid), {})
        check = eval_metrics.execution_check(row, attempt, trace, plan["arms"][arm["index"]], plan["opencode_version"])
        matched = (current is not None and run.get("evaluation_id", row["evaluation_id"]) == row["evaluation_id"]
                   and run.get("label", row["label"]) == row["label"]
                   and run.get("version_id") in (None, row["delivery"].get("version_id"))
                   and sum(not eval_observability._flag(a.get("historical")) for a in row["attempts"]) == 1)
        state, code = _state(row, matched, check)
        check["verified"] = state == "collected"
        usage = eval_metrics._resources(attempt, trace)
        row.update(state=state, code=code, check=check, seconds=usage["seconds"] or usage["trace_seconds"])
        if check["verified"]:
            valid.append({**row, "attempts": [attempt]})
    return valid


def progress(plan: dict, arms: list[dict]) -> dict:
    """Only expose task ordinals, fixed codes and counts in the portable summary."""
    cells, groups, durations = [], [], []
    for arm in arms:
        group = Counter()
        for row in arm["rounds"]:
            index, repeat = position(plan, row["rep"])
            state = row["state"]
            done = state in _TERMINAL
            current = [a for a in row["attempts"] if not eval_observability._flag(a.get("historical"))]
            passed = len(current) == 1 and eval_metrics.graded_result(current[0]) is True
            group["done"] += done
            group["passed"] += passed
            group["verified"] += row["check"]["verified"]
            if done and row["seconds"]:
                durations.append(row["seconds"])
            cells.append({"task": index + 1, "rep": repeat, "arm": arm["index"], "state": state,
                          "code": row["code"], "retries": row["retries"], "platform_passed": passed,
                          "verified": row["check"]["verified"]})
        groups.append({"name": plan["arms"][arm["index"]]["name"], "total": len(arm["rounds"]), **group})
    cells.sort(key=lambda cell: (cell["task"], cell["rep"], cell["arm"]))
    excluded = [cell for cell in cells if cell["state"] in ("excluded", "engineering_failed")]
    remaining = [cell for cell in cells if cell["state"] not in _TERMINAL]
    return {"total": len(cells), "done": len(cells) - len(remaining), "groups": groups,
            "tasks": len(plan["tasks"]), "current": remaining[0]["task"] if remaining else len(plan["tasks"]),
            "platform_passed": sum(g["passed"] for g in groups), "verified": sum(g["verified"] for g in groups),
            "excluded": excluded, "reasons": dict(Counter(cell["code"] for cell in excluded)),
            "states": dict(Counter(cell["state"] for cell in cells)),
            "eta_s": median(durations) * len(remaining) if remaining and len(durations) >= 3 else None}
