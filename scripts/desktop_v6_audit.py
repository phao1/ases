"""Audit single-attempt C1/C development runs. Never select a better retry."""

from __future__ import annotations

import json
import math
import re
from hashlib import sha256
from pathlib import Path

from ases import config
from ases.bench.grade import grade
from ases.bench.schema import RunResult, Task
from ases.core.grep import TOOLS_VERSION
from ases.core.handoff import HandoffEvent
from ases.core.handoff_context import FINAL_CONTEXT
from ases.core.techniques import Techniques
from ases.ledger import Ledger, summarize

BASE = "67bd6d1faf9a90d2c1e3b38c02e6cf5a832a311d"
FLAGS = "index=knowledge,protocol=v2,global_view=on,split=static,consult=off,sweep=off,recursive=off,verify=on,resolve=auto"
_TECH = Techniques.from_flags([FLAGS])
_WINDOW = 200_000


class Hold(ValueError):
    """Only fixed codes may leave the local audit."""


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise Hold(code)


def _number(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _object(items: list[tuple[str, object]]) -> dict:
    data = dict(items)
    _require(len(data) == len(items), "duplicate_field")
    return data


def _read(path: Path) -> bytes:
    _require(path.is_file() and not path.is_symlink() and not path.parent.is_symlink(), "missing_artifact")
    return path.read_bytes()


def _rows(path: Path) -> list[dict]:
    data = _read(path)
    _require(data.endswith(b"\n"), "incomplete_log")
    rows = [json.loads(line, object_pairs_hook=_object) for line in data.splitlines() if line.strip()]
    _require(all(isinstance(row, dict) for row in rows), "invalid_log")
    return rows


def _settings(path: Path) -> dict:
    data = json.loads(_read(path / "exp.json"), object_pairs_hook=_object)
    _require(isinstance(data, dict) and data["exp"] == str(path.resolve()) and data["groups"] == path.name,
             "wrong_arm")
    return {key: value for key, value in data.items() if key not in ("exp", "groups")}


def _task(path: Path, plan: dict, group: str, profile: str, per_arm: float, model: str) -> Task:
    _require(group in ("C1", "C") and path.name == group and not path.is_symlink(), "wrong_arm")
    tasks = path.parent / "tasks.jsonl"
    settings = _settings(path)
    other = path.parent / ("C1" if group == "C" else "C")
    if (other / "exp.json").exists():
        _require(settings == _settings(other), "pair_drift")
    _require(settings["git_commit"] == BASE and settings["model_profile"] == profile and settings["model"] == model
             and settings["tasks"] == str(tasks.resolve()) and settings["only_ids"] == plan["task_id"]
             and settings["tasks_sha256"] == plan["tasks_sha256"] == sha256(_read(tasks)).hexdigest(),
             "identity_drift")
    _require(settings["protocol"] == "v2" and settings["index_profile"] == "knowledge"
             and settings["techniques"] == _TECH.to_dict() and settings["allow_code_change"] is False
             and all(settings.get(k) is None for k in ("only_types", "limit", "formal_protocol_sha256", "proxy_port"))
             and _number(settings["budget"]) and settings["budget"] == per_arm
             and all(type(settings[k]) is int and settings[k] == v for k, v in
                     (("small_window", _WINDOW), ("big_window", 1_000_000), ("reps", 1), ("concurrency", 1)))
             and type(settings["context_window"]) is int and settings["context_window"] >= _WINDOW,
             "experiment_drift")
    only, = _rows(tasks)
    task = Task(**only)
    # Only the pure QA branches of grade() may be reachable here.
    _require(task.id == plan["task_id"] and re.fullmatch(r"[A-Za-z0-9_.-]+", task.id)
             and task.type == plan["kind"] and task.type in ("T2", "T6")
             and plan["stage"] in ("probe", "replicate", "guard") and (task.type == "T2") == (plan["stage"] == "guard")
             and task.tools_mode == "readonly" and task.repo_seed == plan["seed"] and task.repo_tokens == 900_000
             and not task.repo and not task.embedding and not task.hidden_tests
             and type(plan["regions"]) is int and 2 <= plan["regions"] <= config.SWEEP_MIN_REGIONS,
             "not_selected_qa")
    return task


def _result(path: Path, task: Task, group: str, regions: int) -> RunResult:
    only, = _rows(path / "results.jsonl")
    row = RunResult(**only)
    meta = row.meta
    _require(row.group == group and row.task_id == task.id and row.run_id == f"{group}-{task.id}-r0"
             and type(row.success) is bool and isinstance(row.answer_text, str), "unexpected_result")
    effective = _TECH.for_run(multi_agent=group == "C", qa=True, regions=regions)
    _require(meta["git_commit"] == BASE and meta["protocol"] == "v2" and meta["tools_version"] == TOOLS_VERSION
             and meta["index_profile"] == "knowledge" and meta["multi_agent"] is (group == "C") and not meta["cards"]
             and meta["techniques"] == effective.to_dict() and type(meta["window"]) is int and meta["window"] == _WINDOW
             and type(meta["regions"]) is int and meta["regions"] == regions
             and not effective.automatic_review(regions) and not any(k in meta for k in
                     ("max_llm_calls", "max_cost_usd", "conflicts", "verification", "sweep_batches")),
             "effective_drift")
    trace = meta["trace"]
    _require(type(meta["steps"]) is int and isinstance(trace, list) and 0 < len(trace) == meta["steps"] <= 20 + regions
             and all(type(t["step"]) is int and t["step"] == i and isinstance(t["action"], str)
                     for i, t in enumerate(trace)), "bad_trace")
    _require(meta.get("error", "") == row.error and row.error in ("", "step limit"), "runtime_error")
    if row.error:
        _require(not row.success and len(trace) == 20 + regions and row.answer_text == "ANSWER=none", "bad_limit")
    else:
        _require(trace[-1]["action"] == "answer" and grade(task, row.answer_text, path)[0] is row.success,
                 "grade_mismatch")
    return row


def _meter(path: Path, row: RunResult, model: str, per_arm: float) -> dict:
    meta = row.meta
    start = meta["attempt_start"]
    ledger = path / "ledger.jsonl"
    _require(_number(start) and start > 0 and Ledger(ledger).attempt_start(row.run_id) == start, "wrong_attempt")
    calls = _rows(ledger)
    roles = {row.run_id} if row.group == "C1" else {row.run_id, row.run_id + ".expert"}
    for call in calls:
        _require(call["run_id"] in roles and _number(call["ts"]) and call["ts"] >= start
                 and call["model"] == model and type(call["window"]) is int and call["window"] == _WINDOW,
                 "unexpected_call")
        _require(type(call["status"]) is int and 200 <= call["status"] < 300 and call["rejected"] is False
                 and not any(call.get(key) for key in ("unmetered", "usage_estimated", "cost_estimated",
                                                        "pre_rejected", "budget_exhausted", "rate_limited")),
                 "call_failure")
        _require(all(type(call[k]) is int and call[k] >= 0 for k in
                     ("prompt_tokens", "completion_tokens", "cache_hit", "cache_miss"))
                 and call["cache_hit"] + call["cache_miss"] == call["prompt_tokens"]
                 and 0 < call["prompt_tokens"] + call["completion_tokens"] <= _WINDOW
                 and _number(call["cost_usd"]) and _number(call["secs"]), "bad_usage")
    summary = summarize(calls)
    experts = sum(c["run_id"] != row.run_id for c in calls)
    _require(len(calls) - experts == meta["steps"], "main_calls_mismatch")
    expected = ((row.n_calls, "n_calls"), (row.max_prompt_tokens, "max_prompt_tokens"),
                (meta["accepted_max_prompt_tokens"], "max_prompt_tokens"), (row.rejected_calls, "rejected"),
                (meta["max_delivered_tokens"], "max_delivered_tokens"), (meta["unmetered_calls"], "unmetered"),
                (meta["prompt_tokens_total"], "prompt_tokens"), (meta["completion_tokens_total"], "completion_tokens"),
                (meta["cache_hit_total"], "cache_hit"))
    _require(all(type(actual) is int and actual == summary[key] for actual, key in expected)
             and meta.get("estimated_usage_calls", 0) == 0, "ledger_mismatch")
    max_calls, max_cost = config.Budget().c_task_caps(0)
    _require(_number(row.secs) and _number(row.cost_usd) and row.cost_usd == summary["cost_usd"]
             and row.cost_usd <= min(per_arm, max_cost) and row.n_calls <= max_calls, "resource_mismatch")
    tokens = summary["prompt_tokens"] + summary["completion_tokens"]
    return dict(success=row.success, calls=row.n_calls, expert_calls=experts, tokens=tokens,
                noncached_tokens=tokens - summary["cache_hit"], seconds=row.secs, usd=row.cost_usd,
                max_delivered_tokens=summary["max_delivered_tokens"], unmetered=summary["unmetered"],
                rejected=summary["rejected"], window=_WINDOW)


def _handoffs(path: Path, row: RunResult, experts: int) -> list[HandoffEvent]:
    records = _rows(path / "handoffs" / f"{row.run_id}.jsonl")
    events = [HandoffEvent.from_json(json.dumps(data)) for data in records]
    loaded = 0
    for event in events:
        _require(event.run_id == row.run_id and _number(event.ts) and event.ts >= row.meta["attempt_start"]
                 and type(event.step) is int and 0 <= event.step < row.meta["steps"]
                 and event.kind in ("load", "claim", "query", "answer"), "wrong_handoff")
        if event.call_run_id == row.run_id + ".expert":
            turn = row.meta["trace"][event.step]
            _require(row.group == "C" and turn["action"] == "ask_region", "unexpected_expert")
            role = "expert:" + str(turn["args"]["region"])
            _require((event.kind, event.src, event.dst) in {
                ("load", "repository", role), ("query", role, "repository"), ("claim", role, "board"),
            }, "wrong_expert")
            loaded += event.kind == "load"
        else:
            source = event.kind == "load" and event.src.startswith(("index:", "tool:")) and event.dst == "orchestrator"
            note = event.kind == "claim" and event.dst in ("board", "orchestrator", FINAL_CONTEXT)
            answer = event.kind == "answer" and event.dst == "user"
            _require(event.call_run_id == row.run_id and (source or event.src == "orchestrator" and (note or answer)),
                     "unexpected_role")
    _require(loaded == experts, "expert_calls_mismatch")
    final = [e for e in events if e.kind == "answer" or e.dst == FINAL_CONTEXT]
    if row.error:
        _require(not final, "unexpected_terminal")
    else:
        _require(len(final) == 2 and final == events[-2:] and final[0].dst == FINAL_CONTEXT
                 and final[1].kind == "answer" and all(e.step == row.meta["steps"] - 1 for e in final),
                 "bad_terminal")
    return events


def audit_arm(path: Path, plan: dict, group: str, profile: str, per_arm: float,
              model: str) -> tuple[RunResult, list[HandoffEvent], dict]:
    """Return local evidence and exportable counts. An invalid arm cannot score a win."""
    try:
        task = _task(path, plan, group, profile, per_arm, model)
        row = _result(path, task, group, plan["regions"])
        metrics = _meter(path, row, model, per_arm)
        return row, _handoffs(path, row, metrics["expert_calls"]), metrics
    except Hold:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise Hold("missing_or_invalid_artifact") from None
