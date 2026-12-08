"""Project result records onto the fields needed for numerical reports."""

import builtins
import re
from typing import Any, get_args

from ases.bench.schema import TaskType
from ases.compare.report import CALL_LABELS, OUTCOME_LABELS

_IDS = {"id", "task_id", "run_id", "call_run_id", "job_id", "session_id"}
_ID = re.compile(r"[A-Za-z0-9_.-]{1,256}")
_GROUP = re.compile(r"[A-Z][A-Za-z0-9]{0,7}")
_HASH = re.compile(r"[a-f0-9]{40}(?:\+dirty)?|[a-f0-9]{64}")
_HASH_FIELDS = {"git_commit", "code_commit", "sha256", "task_sha256", "tasks_sha256", "tree_sha256"}
_STATUSES = OUTCOME_LABELS.keys() | CALL_LABELS.keys()
_TYPES = set(get_args(TaskType))
_EVENTS = {
    "load", "claim", "query", "answer", "started", "finished", "activity", "call", "usage",
    "error", "message", "turn_completed", "turn_started",
}
_ENUMS = {
    "mode": {"qa", "edit", "exact", "inferred", "estimated", "unknown"},
    "protocol": {"v1", "v2"}, "status": _STATUSES, "state": _STATUSES,
    "type": _TYPES | _EVENTS, "task_type": _TYPES, "kind": _EVENTS,
}
_MEASURES = frozenset("""
    accepted_max_prompt_tokens attempt_start big_window budget budget_exhausted budget_usd cache_hit
    cache_hit_total cache_miss cache_miss_total cached_input_tokens call_count calls completion_tokens
    completion_tokens_total concurrency cost cost_c_over_b cost_estimated cost_usd created_at
    delivered_tokens diff_truncated duration duration_s elapsed_secs estimated_prompt_tokens exit_code
    false_claims false_claims_known_runs final_extra_count finished_at infra_attempts input_tokens
    k latency latency_s leaks leaks_known_runs limit map_tokens max_calls max_cost_usd max_delivered
    max_delivered_tokens max_llm_calls max_output_tokens max_prompt_tokens max_tokens n_calls n_msgs
    n_tools output_tokens peak pre_rejected prompt_tokens prompt_tokens_total rejected rejected_calls rep
    repo_seed repo_tokens reps run_count runs secs seconds seconds_c_over_b small_window started_at status
    step steps success tests_ok time timed_out tokens total_tokens trace_count truth_items ts
    unmetered unmetered_calls unverified_acceptances unverified_acceptances_known_runs usd window
    window_compliant
""".split())
_OBJECTS = {"meta", "spec", "baseline", "test", "repo", "ratios"}
_SERIES = {"series", "call_series", "token_series", "time_series", "cost_series", "tokens", "times", "costs"}
_MEASURE_TABLES = {
    "funnel": {"s1", "s2", "s3", "s4"},
    "stage_known": {"s1", "s2", "s3", "s4"},
    "losses": {"final", "retained_not_final", "handoff_loss", "visible_not_surfaced", "never_visible", "unknown"},
    "modes": {"exact", "inferred", "estimated", "unknown", "handoff", "pi", "legacy", "whole-repo"},
}
_MEASURE_TABLES["loss_shares"] = _MEASURE_TABLES["losses"]
_EXCEPTIONS = {name for name, value in vars(builtins).items()
               if isinstance(value, type) and issubclass(value, Exception)} | {
    "BudgetExhausted", "ContextOverflow", "GatewayError", "PromptOverflow", "ReplError",
}
_ERRORS = {
    "budget exhausted": "BudgetExhausted",
    "cancelled": "Cancelled",
    "context overflow": "ContextOverflow",
    "pi exited": "PiError",
    "pi timed out": "TimeoutError",
    "repo exceeds window": "ContextOverflow",
    "step limit": "StepLimit",
}


def _error(text: str) -> str:
    if not text.strip():
        return ""
    if text.startswith("infra:"):
        return "infra: upstream" if text.startswith("infra: upstream") else "infra: Error"
    if match := re.match(r"([A-Za-z_][A-Za-z0-9_]*)(?:[(:]|$)", text):
        if match[1] in _EXCEPTIONS:
            return match[1]
    return next((kind for start, kind in _ERRORS.items() if text.lower().startswith(start)), "Error")


def _measure(value: Any) -> bool:
    return value is None or type(value) in (int, float, bool)


def _series(items: list) -> list:
    values = []
    for item in items:
        if _measure(item):
            values.append(item)
        elif isinstance(item, dict):
            values.append(summarize(item))
        elif isinstance(item, list) and all(_measure(point) or isinstance(point, str) and point in CALL_LABELS
                                            for point in item):
            values.append(item)
    return values


def _groups(value: Any) -> Any:
    if isinstance(value, dict):
        return {group: summarize(data) for group, data in value.items()
                if _GROUP.fullmatch(group) and isinstance(data, dict)}
    if isinstance(value, list):
        return [summarize(group) if isinstance(group, dict) else group for group in value
                if isinstance(group, dict) or isinstance(group, str) and _GROUP.fullmatch(group)]
    if isinstance(value, str) and all(_GROUP.fullmatch(group) for group in value.split(",")):
        return value
    return None


def summarize(record: dict[str, Any]) -> dict[str, Any]:
    """Keep known identifiers, status fields, and measurements from each record."""
    summary = {}
    for key, value in record.items():
        if key in _MEASURES and _measure(value):
            summary[key] = value
        elif key in _ENUMS and isinstance(value, str) and value in _ENUMS[key]:
            summary[key] = value
        elif key in _IDS and isinstance(value, str):
            # Redacted identifiers still need to match corresponding rows in other artifacts.
            summary[key] = value if _ID.fullmatch(value) or value in {"<host>", "<email>", "[redacted]", "~"} else ""
        elif key == "group" and isinstance(value, str) and _GROUP.fullmatch(value):
            summary[key] = value
        elif key in _HASH_FIELDS and isinstance(value, str) and _HASH.fullmatch(value):
            summary[key] = value
        elif isinstance(value, str) and (key == "error" or key == "message" and record.get("type") == "error"):
            summary[key] = _error(value)
        elif key in _OBJECTS and isinstance(value, dict):
            summary[key] = summarize(value)
        elif key in _SERIES and isinstance(value, list):
            summary[key] = _series(value)
        elif key == "groups" and (groups := _groups(value)) is not None:
            summary[key] = groups
        elif key in _MEASURE_TABLES and isinstance(value, dict):
            summary[key] = {label: item for label, item in value.items()
                            if label in _MEASURE_TABLES[key] and _measure(item)}
        elif key in {"runs", "by_protocol", "by_task_type"} and isinstance(value, dict):
            allowed = {"by_protocol": {"v1", "v2"}, "by_task_type": _TYPES}.get(key)
            summary[key] = {label: summarize(item) for label, item in value.items() if isinstance(item, dict)
                            and (_ID.fullmatch(label) if allowed is None else label in allowed)}
        elif key == "combined_from" and isinstance(value, list):
            summary[key] = []  # spend.py uses the presence of this field to skip merged ledgers.
    return summary
