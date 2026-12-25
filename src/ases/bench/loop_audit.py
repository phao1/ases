"""Read-only, one-variable diagnostics for two local C runs of the same dev suite."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from pathlib import Path
from statistics import fmean

from ases import config
from ases.ledger import summarize

from .loop_exposure import exposure
from .report import MIN_PAIRS, bootstrap_interval
from .schema import Embedding, RunResult, Task, read_results, read_tasks

SUITES = {
    "small": "s0-180k/dev.jsonl",
    "shop": "s0-900k/dev.jsonl",
    "nav2m": "s0-900k/dev.jsonl",
    "edits": "s0-900k-edit/dev.jsonl",
    "docs": "synthdocs/dev/tasks.jsonl",
    "cross": "synthdocs/cross/tasks.jsonl",
}
_REQUIRED = ("model", "model_profile", "git_commit", "small_window", "big_window", "context_window",
             "tasks_sha256", "groups", "reps", "concurrency", "budget", "techniques")


class Hold(ValueError):
    """Public reason code. Never populate it with input data."""


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise Hold(reason)


def _settings(folder: Path) -> dict:
    data = json.loads((folder / "exp.json").read_bytes())
    _require(isinstance(data, dict) and all(data.get(k) is not None for k in _REQUIRED), "missing_settings")
    _require(data["groups"] == "C" and not data.get("formal_protocol_sha256"), "not_dev_c")
    _require(isinstance(data["techniques"], dict) and all(type(v) is str for v in data["techniques"].values()),
             "invalid_switches")
    _require(all(isinstance(data[k], str) and data[k] for k in ("model", "model_profile"))
             and re.fullmatch("[a-f0-9]{40}", data["git_commit"]) is not None, "invalid_identity")
    _require(_number(data["budget"]) and data["reps"] <= 1000, "invalid_limits")
    _require(all(type(data[k]) is int and data[k] > 0 for k in
                 ("reps", "small_window", "big_window", "context_window", "concurrency"))
             and data["small_window"] <= data["context_window"], "invalid_limits")
    return data


def _different(a: dict, b: dict) -> set[str]:
    return {k for k in a.keys() | b.keys() if k not in a or k not in b or a[k] != b[k]}


def _plan(settings: dict, suite: str) -> list[Task]:
    path = config.REPO_ROOT / "bench" / "data" / SUITES[suite]
    tasks = read_tasks(path)
    raw = path.read_bytes()
    if suite == "nav2m":
        # Same serialization as gen-embed, without trusting a path from exp.json.
        tasks = [replace(t, repo_tokens=2_000_000, embedding=Embedding(t.repo_tokens, 7)) for t in tasks]
        encoded = []
        for task in tasks:
            record = asdict(task)
            if task.repo is None:
                del record["repo"]
            encoded.append(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        raw = "".join(encoded).encode()
    _require(settings["tasks_sha256"] == hashlib.sha256(raw).hexdigest(), "suite_mismatch")
    for field, attr in (("only_ids", "id"), ("only_types", "type")):
        if settings.get(field):
            selected = {word.strip() for word in settings[field].split(",") if word.strip()}
            _require(selected <= {getattr(t, attr) for t in tasks}, "unknown_filter")
            tasks = [t for t in tasks if getattr(t, attr) in selected]
    limit = settings.get("limit")
    _require(limit is None or type(limit) is int and limit > 0, "bad_limit")
    tasks = tasks[:limit]
    _require(bool(tasks) and len(tasks) == len({t.id for t in tasks}), "empty_or_duplicate_task")
    return tasks


def _number(x: object) -> bool:
    return type(x) in (float, int) and math.isfinite(x) and x >= 0


def _counts(row: RunResult, settings: dict, ledger: list[dict]) -> dict:
    meta = row.meta
    _require(isinstance(meta, dict) and row.group == "C" and type(row.success) is bool, "ungraded")
    _require(isinstance(row.error, str) and not row.error.startswith("infra:"), "infra")
    _require(row.error != "budget exhausted", "budget_exhausted")
    _require(not row.error or (not row.success and (
        row.error == "step limit" or row.error.startswith("8 consecutive unusable model replies.")
    )), "runtime_error")
    _require(meta.get("git_commit") == settings["git_commit"] and meta.get("window") == settings["small_window"],
             "version_or_window_drift")
    _require(isinstance(meta.get("techniques"), dict), "missing_effective_switches")
    start = meta.get("attempt_start")
    _require(_number(start) and start > 0, "missing_attempt")
    calls = [c for c in ledger if c["ts"] >= start]
    _require(bool(calls), "missing_ledger")
    for call in calls:
        _require(call.get("model") == settings["model"], "provider_drift")
        _require(type(call.get("window")) is int and 0 < call["window"] <= settings["small_window"],
                 "bad_call_window")
        _require(not any(call.get(key) for key in ("unmetered", "usage_estimated", "rejected", "budget_exhausted"))
                 and type(call.get("status")) is int and 200 <= call["status"] < 300, "call_failure")
        _require(all(type(call.get(k)) is int and call[k] >= 0 for k in ("prompt_tokens", "completion_tokens"))
                 and 0 < call["prompt_tokens"] + call["completion_tokens"] <= call["window"], "bad_usage")
    summary = summarize(calls)
    pairs = [(row.n_calls, "n_calls"), (row.rejected_calls, "rejected"),
             (meta.get("max_delivered_tokens"), "max_delivered_tokens"),
             (meta.get("prompt_tokens_total"), "prompt_tokens"),
             (meta.get("completion_tokens_total"), "completion_tokens"),
             (meta.get("unmetered_calls"), "unmetered")]
    _require(all(type(value) is int and value == summary[key] for value, key in pairs)
             and meta.get("estimated_usage_calls", 0) == 0, "ledger_mismatch")
    _require(_number(row.secs) and _number(row.cost_usd) and row.cost_usd == summary["cost_usd"], "resource_mismatch")
    return {"tokens": summary["prompt_tokens"] + summary["completion_tokens"], "calls": row.n_calls,
            "expert_calls": sum(c["run_id"] == row.run_id + ".expert" for c in calls),
            "seconds": row.secs, "usd": row.cost_usd}


def _read(folder: Path, settings: dict, expected: dict[str, str]) -> tuple[dict, dict, float, float]:
    rows: dict[str, RunResult] = {}
    for row in read_results(folder / "results.jsonl"):
        key = row.run_id
        _require(key in expected and expected[key] == row.task_id, "unexpected_result")
        if key in rows:
            older = rows[key]
            _require(older.error.startswith("infra:") and not older.success and
                     older.meta["attempt_start"] < row.meta["attempt_start"], "duplicate_result")
        rows[key] = row
    _require(rows.keys() == expected.keys(), "incomplete")
    # Resolve exact parent names even for task IDs containing dots.
    calls = defaultdict(list)
    with (folder / "ledger.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            call = json.loads(line)
            _require(isinstance(call, dict) and isinstance(call.get("run_id"), str)
                     and _number(call.get("ts")), "bad_ledger")
            key = call["run_id"]
            while key not in expected and "." in key:
                key = key.rsplit(".", 1)[0]
            _require(key in expected, "unexpected_call")
            _require(_number(call.get("cost_usd")) and not call.get("cost_estimated"), "invalid_cost")
            calls[key].append(call)
    total = math.fsum(c["cost_usd"] for entries in calls.values() for c in entries)
    _require(total <= settings["budget"], "arm_over_budget")
    stats = {k: _counts(row, settings, calls[k]) for k, row in rows.items()}
    # A retry replaces a decision, never a bill. Account for historical
    # attempts separately without charging the final attempt twice.
    past = math.fsum(c["cost_usd"] for key, entries in calls.items() for c in entries
                     if c["ts"] < rows[key].meta["attempt_start"])
    return rows, stats, total, past


def audit(base: Path, candidate: Path, suite: str, variable: str) -> dict:
    """Fail closed on drift. Export no prompts, paths, answers, model names or trace contents."""
    a, b = _settings(base), _settings(candidate)
    _require(variable in {"recall", "split", "global_view", "handoff", "consistency", "merge",
                          "consult_rounds"}, "unsupported_variable")
    _require(_different(a, b) <= {"exp", "tasks", "techniques"}, "configuration_drift")
    _require(base.resolve() != candidate.resolve(), "same_folder")
    _require(_different(a["techniques"], b["techniques"]) == {variable}, "not_one_variable")
    tasks = _plan(a, suite)
    ids = {t.id: [f"C-{t.id}-r{i}" for i in range(a["reps"])] for t in tasks}
    expected = {key: name for name, keys in ids.items() for key in keys}
    left, old, old_usd, old_retry = _read(base, a, expected)
    right, new, new_usd, new_retry = _read(candidate, b, expected)
    strata = defaultdict(list)
    cells: Counter[str] = Counter()
    review = []
    for n, task in enumerate(tasks, 1):
        keys = ids[task.id]
        for key in keys:
            x, y = left[key].meta["techniques"], right[key].meta["techniques"]
            _require(_different(x, y) == {variable}, "effective_switch_drift")
            for cfg, effective in ((a, x), (b, y)):
                _require(all(v == "auto" or effective.get(k) == v for k, v in cfg["techniques"].items()),
                         "ignored_setting")
        before = fmean(left[k].success for k in keys)
        after = fmean(right[k].success for k in keys)
        strata[task.repo_seed, task.type].append(after - before)
        cell = ("both" if before >= .5 else "gain") if after >= .5 else ("loss" if before >= .5 else "neither")
        cells[cell] += 1
        if after < 1 or before < 1:
            review.append({"ordinal": n, "type": task.type, "base": before, "candidate": after,
                           "primary_cause": None, "evidence_step": None})
    delta = fmean(d for values in strata.values() for d in values)
    informative = len({r.success for arm in (left, right) for r in arm.values()}) > 1
    interval = (bootstrap_interval(list(strata.values()), 20261202, 10_000)
                if len(tasks) >= MIN_PAIRS and informative else None)
    activity = {"base": exposure(variable, left, right, old), "candidate": exposure(variable, right, left, new)}
    status = "diagnostic" if interval else "pilot"
    if not any(side["active"] for side in activity.values()):
        status = "no_signal"
    return {"status": status, "suite": suite, "variable": variable, "exposure": activity,
            "commit": a["git_commit"], "tasks": len(tasks), "pairs": len(expected),
            "cells": {k: cells[k] for k in ("both", "neither", "gain", "loss")},
            "success_delta": delta, "ci95": interval,
            "total_usd": {"base": old_usd, "candidate": new_usd},
            "retry_usd": {"base": old_retry, "candidate": new_retry},
            "per_pair_delta": {k: fmean(new[key][k] - old[key][k] for key in expected)
                               for k in ("tokens", "calls", "expert_calls", "seconds", "usd")}, "review": review}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--suite", choices=SUITES, required=True)
    parser.add_argument("--variable", required=True)
    args = parser.parse_args(argv)
    try:
        report = audit(args.base, args.candidate, args.suite, args.variable)
        print(json.dumps(report, allow_nan=False, sort_keys=True, indent=2))
    except Hold as exc:
        print(f"HOLD: {exc}", file=sys.stderr)
        return 2
    except (ValueError, KeyError, IndexError, AttributeError, TypeError, OverflowError, OSError):
        # Exception text may contain arbitrary strings from local archives.
        print("HOLD: incomplete, incomparable or unmetered pair", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
