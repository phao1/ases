"""Project completed benchmark attempts into the public, read-only task comparison."""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path

from ases.bench import grade
from ases.core.source_metrics import numeric_metrics
from ases.call_chart import MAX_CALLS, Call, call_series, chart_svg, sample_calls
from ases.bench.schema import QA_TYPES, RunResult, Task

from portal_replay import ASES_GROUPS, FamilyCalls, ReplayCall, replay_calls, sampled_replay

GROUPS = ("C", "B", "B0", "A", "C1", "Cv1", "C1v1")
_ACTION_FIELDS = {
    "read": ("address", "page"), "expand": ("node", "page"),
    "map": ("tokens",), "read_symbol": ("symbol",), "ask_region": ("region", "question"),
    "grep": ("pattern",), "callers": ("symbol",), "impact": ("symbol",),
    "calc": ("expr", "expression"), "list_regions": ("page",), "sweep": ("question",),
    "delegate": ("file", "instruction"), "replace": ("file",), "run_tests": (), "done": (),
    "answer": ("value",), "invalid": (), "read_file": ("file", "start_line", "end_line"),
    "list_files": ("prefix", "page"), "create_file": ("file",),
}


@dataclass(frozen=True)
class TraceStep:
    step: int
    action: str
    detail: str


@dataclass(frozen=True)
class Attempt:
    group: str
    repeat: int
    status: str
    answer: str
    audit_counts: tuple[int, int] | None
    calls: int
    usd: float
    seconds: float
    window: int
    max_delivered: int | None
    unmetered: int
    call_count: int
    series: list[Call]
    replay: list[ReplayCall]
    map_tokens: int | None
    trace: list[TraceStep]
    trace_count: int
    source_metrics: dict | None = None


@dataclass(frozen=True)
class TaskView:
    id: str
    type: str
    k: int
    prompt: str
    truth: int | list[str] | None
    attempts: list[Attempt]


@dataclass(frozen=True)
class TaskSet:
    id: str
    label: str
    small: int
    big: int
    tasks: list[TaskView]


def private_location(path: Path) -> bool:
    return any(part == ".env" or part.startswith(".env.") for part in path.parts)


def formal_location(path: Path) -> bool:
    return any(part.casefold() in {"formal", "ecc-v1"} for part in path.parts)


def artifact(path: Path, root: Path) -> Path | None:
    """Only follow benchmark metadata to non-secret files inside the selected data root."""
    resolved = path.resolve()
    if (private_location(path) or private_location(resolved)
            or formal_location(path) or formal_location(resolved)
            or not resolved.is_relative_to(root)):
        return None
    return resolved


def excerpt(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit - 1].rstrip() + "…" if limit else ""


def final_line(row: RunResult, task: Task) -> str:
    text = row.answer_text
    if task.type == "T2" and (answers := list(grade._ANSWER.finditer(text))):
        return "ANSWER=" + answers[-1][1].strip()
    if task.type in {"T6", "R6"}:
        pattern = grade._AUDIT_NAME if task.type == "T6" else grade._DOTTED_NAME
        if entries := grade._audit_entries(text, pattern):
            return "ANSWER=" + ", ".join(entries)
    return next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")


def audit_counts(row: RunResult, task: Task) -> tuple[int, int] | None:
    """Use the recorded QA grader's missed/extra counts when the full lists are available."""
    if task.type not in {"T6", "R6"} or row.success or row.error:
        return None
    detail = row.meta.get("grade_detail", "")
    match = re.search(r"missed=(\[.*?\]), extra=(\[.*\])\s*$", detail[-500:])
    if match is None:
        return None
    try:
        missed, extra = map(ast.literal_eval, match.groups())
    except (SyntaxError, ValueError):
        return None
    if isinstance(missed, list) and isinstance(extra, list):
        return len(missed), len(extra)
    return None


def ground_truth(task: Task, clean: Callable[[str], str]) -> int | list[str] | None:
    if task.type == "T2":
        return task.answer
    if task.type == "T6":
        names = task.meta.get("violations", [])
    elif task.type in {"R4", "R6"}:
        names = [item.get("function", "") for item in task.meta.get("mutations", [])]
        names = names or task.meta.get("violations", [])
    elif task.type == "T3":
        names = []
        for patch in task.meta.get("reference_patch", []):
            # SynthShop's T3 reference changes consist of top-level function definitions.
            match = re.match(r"def ([A-Za-z_][\w]*)\(", patch.get("new", ""))
            if match:
                module = Path(patch["file"]).with_suffix("").as_posix().replace("/", ".")
                names.append(f"{module}.{match[1]}")
    else:
        names = [task.meta.get("bug_symbol", "")]
    safe = [clean(name) for name in names if isinstance(name, str)]
    return list(dict.fromkeys(filter(None, safe))) or None


def trace_steps(row: RunResult, clean: Callable[[str], str]) -> tuple[list[TraceStep], int]:
    if row.group not in ASES_GROUPS:
        return [], 0
    steps = row.meta.get("trace") or []
    output = []
    last_question = None
    for i, item in enumerate(steps[:64]):
        action = item.get("action")
        args = {**item.get("args", {}), **({"value": item["value"]} if "value" in item else {})}
        details = []
        for key in _ACTION_FIELDS.get(action, ()):
            value = args.get(key)
            if isinstance(value, list):
                value = ", ".join(str(part) for part in value if isinstance(part, (str, int)))
            if isinstance(value, (str, int)):
                text = " ".join(clean(str(value)).split())
                if key == "question":
                    text, last_question = ("同上问题" if text == last_question else text), text
                details.append(text)
        output.append(TraceStep(item.get("step", i) + 1, action if action in _ACTION_FIELDS else "other",
                                excerpt(" · ".join(filter(None, details)), 136)))
    return output, len(steps)


class AttemptLedgers:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.ledgers: dict[Path, FamilyCalls] = {}

    def _read(self, exp: Path, run_id: str) -> tuple[str, float, list[dict]]:
        ledger = artifact(exp / "ledger.jsonl", self.root)
        if ledger is None:
            return run_id, 0, []
        if ledger not in self.ledgers:
            self.ledgers[ledger] = FamilyCalls(ledger)
        start, entries = self.ledgers[ledger].attempt(run_id)
        return run_id, start, entries

    def attempt(self, exp: Path, row: RunResult) -> tuple[str, float, list[dict]]:
        source = row.meta.get("source_exp")
        if isinstance(source, str) and source:
            candidate = artifact(self.root / source, self.root)
            if candidate is not None and candidate != exp:
                # The combined experiment relabels old groups and omits attempt start sidecars.
                original = row.group.removesuffix("v1") + row.run_id.removeprefix(row.group)
                attempt = self._read(candidate, original)
                if attempt[1] or attempt[2]:
                    return attempt
        return self._read(exp, row.run_id)


def ratio_views(specs: Sequence[dict], results: dict[Path, list[RunResult] | None],
                tasks_by_exp: dict[Path, list[Task]], ledger: AttemptLedgers, glossary: dict,
                clean: Callable[[str], str]) -> tuple[TaskSet, ...]:
    def view(row: RunResult, task: Task, exp: Path, small: int, big: int) -> Attempt:
        parent, start, entries = ledger.attempt(exp, row)
        series = call_series(entries)
        sample = sample_calls(series, MAX_CALLS)
        replay = sampled_replay(sample, series, replay_calls(entries, series, row.group, parent, start))
        metered = [used for _, used, state in series if state == "delivered" and used is not None]
        maximum = max(metered) if metered else row.meta.get("max_delivered_tokens") or None
        trace, trace_count = trace_steps(row, clean)
        repeat = re.search(r"-r(\d+)$", row.run_id)
        window = {"small": small, "big": big}[glossary["groups"][row.group]["window"]]
        return Attempt(
            row.group, int(repeat[1]) if repeat else 0,
            ("infra" if row.error.startswith("infra:") else "ungraded" if row.success is None
             else "pass" if row.success else "fail"),
            excerpt(clean(final_line(row, task)), 900), audit_counts(row, task), len(series) if entries else row.n_calls, row.cost_usd, row.secs,
            row.meta.get("window") or window,
            maximum, max(row.meta.get("unmetered_calls", 0),
                         sum(state == "unmetered" for _, _, state in series)),
            len(series), sample, replay,
            row.meta.get("map_tokens") if row.group in ASES_GROUPS else None, trace, trace_count,
            numeric_metrics(row.meta.get("source_metrics", {})) or None,
        )

    sets = []
    for spec in specs:
        exp = spec["exp"]
        small, big = spec["small"], spec["big"]
        rows: dict[str, list[RunResult]] = defaultdict(list)
        for row in sorted(results.get(exp) or [], key=lambda row: row.run_id):
            if row.group in GROUPS:
                rows[row.task_id].append(row)
        tasks = [
            TaskView(clean(task.id), task.type, task.k, excerpt(clean(task.prompt), 4500),
                     ground_truth(task, clean), [
                         view(row, task, exp, small, big) for row in rows[task.id]
                         if row.group != "B0" or task.type in QA_TYPES
                     ])
            for task in tasks_by_exp[exp]
            if task.id in rows
            and any(row.group != "B0" or task.type in QA_TYPES for row in rows[task.id])
        ]
        sets.append(TaskSet(clean(spec["id"]), clean(spec["label"]), small, big, tasks))
    return tuple(sets)


@dataclass(frozen=True)
class ExportLimits:
    calls: int
    steps: int
    prompt: int
    answer: int
    diff: int


EXPORT_LIMITS = (
    ExportLimits(MAX_CALLS, 64, 4500, 900, 20_000),
    ExportLimits(MAX_CALLS, 32, 2000, 500, 8_000),
    ExportLimits(100, 32, 2000, 500, 8_000),
    ExportLimits(32, 16, 800, 250, 2_000),
    ExportLimits(0, 0, 0, 0, 0),
)


def export_views(sets: tuple[TaskSet, ...], limits: ExportLimits, glossary: dict,
                 task_limit: int | None = None) -> list[dict]:
    def export_task(task: TaskView, small: int, big: int) -> dict:
        ceilings: dict[int, int] = defaultdict(lambda: max(small, big))
        for run in task.attempts:
            ceilings[run.repeat] = max(ceilings[run.repeat], run.window, run.max_delivered or 0,
                                       max((used or 0 for _, used, _ in run.series), default=0))
        attempts = []
        for run in task.attempts:
            series = sample_calls(run.series, limits.calls)
            encoded = asdict(run)
            encoded.update(series=series, replay=sampled_replay(series, run.series, run.replay),
                           trace=encoded["trace"][:limits.steps],
                           answer=excerpt(run.answer, limits.answer),
                           chart=chart_svg(escape(glossary["groups"][run.group]["name"]), run.window, run.call_count, series,
                                           ceilings[run.repeat], small) if series else None)
            attempts.append(encoded)
        return {"id": task.id, "type": task.type, "k": task.k, "prompt": excerpt(task.prompt, limits.prompt),
                "truth": task.truth, "attempts": attempts}

    return [
        {"id": item.id, "label": item.label, "small": item.small, "big": item.big,
         "task_count": len(item.tasks),
         "tasks": [export_task(task, item.small, item.big) for task in item.tasks[:task_limit]]}
        for item in sets
    ]
