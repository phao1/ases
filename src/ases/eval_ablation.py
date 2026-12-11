"""Summaries and paired comparisons of platform attempts."""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from math import isfinite

from ases.abilities import ALL
from ases.bench.report import _sign_test
from ases.eval_catalog import _NO_DATE, _date
from ases.eval_observability import attempt_id


def _counts() -> dict[str, int]:
    return {"passed": 0, "graded": 0, "runs": 0}


def _number(value: object) -> int | float | None:
    return value if type(value) in (int, float) and 0 <= value < 2**63 and isfinite(value) else None


def _task(row: dict) -> str | None:
    task = row.get("task")
    task = task if isinstance(task, dict) else {}
    for value in (task.get("short_id"), row.get("short_id"), row.get("task_short_id"),
                  task.get("id"), row.get("task_id"), task.get("name")):
        if isinstance(value, str) and value.strip():
            return value.strip()
        if type(value) is int:
            return str(value)
    return None


def arm_totals(rounds: list[dict], traces: dict[tuple[int, str], dict]) -> tuple[dict, dict, dict[str, dict]]:
    stats = {**_counts(), "broken": 0}
    uses = {"traced": 0, "abilities": {ability: {"runs": 0, "calls": 0} for ability in ALL}}
    tasks = defaultdict(_counts)
    resources = {"tokens_per_run": (0, 0), "tool_calls_per_run": (0, 0), "seconds_per_run": (0, 0)}
    for round_ in rounds:
        attempts = round_["attempts"]
        for metric, fields in (("tokens_per_run", ("tokens_total", "total_tokens")),
                               ("tool_calls_per_run", ("tool_calls", "tool_calls_total", "total_tool_calls"))):
            total = next((n for field in fields if (n := _number(round_["run"].get(field))) is not None), None)
            if attempts and total is not None:
                amount, count = resources[metric]
                resources[metric] = amount + total, count + len(attempts)
        for attempt in attempts:
            status, resolved = attempt.get("status"), attempt.get("resolved")
            resolved = resolved if type(resolved) in (bool, int) and resolved in (0, 1) else None
            broken = status in ("error", "aborted")
            graded = not broken and (resolved is not None or status == "failed")
            passed = graded and resolved in (True, 1)
            stats["broken"] += int(broken)
            task = _task(attempt)
            for counts in (stats,) if task is None else (stats, tasks[task]):
                counts["runs"] += 1
                counts["graded"] += int(graded)
                counts["passed"] += int(passed)
            ident = attempt_id(attempt)
            trace = traces.get((round_["rep"], ident)) if ident is not None else None
            if trace is not None:
                uses["traced"] += 1
                for ability, counts in uses["abilities"].items():
                    calls = trace["abilities"].get(ability, 0)
                    counts["runs"] += int(calls > 0)
                    counts["calls"] += calls
            start, finish = _date(attempt.get("started_at")), _date(attempt.get("finished_at"))
            seconds = ((finish - start).total_seconds() if _NO_DATE < start <= finish else
                       trace.get("seconds") if trace is not None else None)
            if seconds is not None:
                amount, count = resources["seconds_per_run"]
                resources["seconds_per_run"] = amount + seconds, count + 1
    stats["pass_rate"] = stats["passed"] / stats["graded"] if stats["graded"] else None
    stats.update({metric: amount / count if count else None for metric, (amount, count) in resources.items()})
    return stats, uses, dict(tasks)


def versus(reference: dict[str, dict], arm: dict[str, dict]) -> dict:
    differences = []
    for task in reference.keys() & arm.keys():
        first, second = reference[task], arm[task]
        if first["graded"] and second["graded"]:
            differences.append(Fraction(second["passed"], second["graded"]) - Fraction(first["passed"], first["graded"]))
    better = sum(delta > 0 for delta in differences)
    worse = sum(delta < 0 for delta in differences)
    p_value = _sign_test(better, worse)
    verdict = "too_few" if better + worse < 6 else "unclear" if p_value >= .05 else "better" if better > worse else "worse"
    return {"tasks": len(differences), "better": better, "worse": worse, "same": len(differences) - better - worse,
            "delta": float(sum(differences) / len(differences)) if differences else None,
            "p_value": p_value, "verdict": verdict}


def task_cells(chosen: list[str], arms: list[dict[str, dict]]) -> list[dict]:
    seen = set().union(*arms)
    return [{"task": task, "cells": [arm.get(task, _counts()) for arm in arms]}
            for task in [*chosen, *sorted(seen.difference(chosen))]]
