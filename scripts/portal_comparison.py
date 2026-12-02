"""Project completed benchmark attempts into the public, read-only task comparison."""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from ases.bench import grade, report
from ases.bench.schema import QA_TYPES, RunResult, Task
from ases.ledger import Ledger


GROUPS = ("C", "B", "B0", "A", "C1")
MAX_CALLS = 400
_ACTION_FIELDS = {
    "map": ("tokens",), "read_symbol": ("symbol",), "ask_region": ("region", "question"),
    "grep": ("pattern",), "callers": ("symbol",), "impact": ("symbol",),
    "calc": ("expr", "expression"), "list_regions": ("page",), "sweep": ("question",),
    "delegate": ("file", "instruction"), "replace": ("file",), "run_tests": (), "done": (),
    "answer": ("value",), "invalid": (),
}
# (Ordinal in the attempt, input + output, delivery state). A null value denotes missing usage.
type Call = tuple[int, int | None, str]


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
    map_tokens: int | None
    trace: list[TraceStep]
    trace_count: int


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
    if row.group != "C":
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
                    # Fan-out to many regions repeats one question; show it once.
                    # Questions differ only after a long shared prefix, so compare the prefix.
                    key_text = text[:96]
                    text, last_question = ("同上问题" if key_text == last_question else text), key_text
                details.append(text)
        output.append(TraceStep(item.get("step", i) + 1, action if action in _ACTION_FIELDS else "other",
                                excerpt(" · ".join(filter(None, details)), 136)))
    return output, len(steps)


class FamilyCalls:
    """Read each ledger once; retain Ledger's exact parent/child and attempt-start rules."""

    def __init__(self, path: Path) -> None:
        self.ledger = Ledger(path)
        self.families: dict[str, list[dict]] = defaultdict(list)
        for entry in self.ledger.entries():
            if not isinstance(run_id := entry.get("run_id"), str):
                continue
            self.families[run_id].append(entry)
            # Task IDs may contain dots; match only complete dot-separated prefixes.
            for match in re.finditer(r"\.", run_id):
                self.families[run_id[:match.start()]].append(entry)

    def attempt(self, run_id: str) -> list[dict]:
        start = self.ledger.attempt_start(run_id)
        entries = [entry for entry in self.families.get(run_id, ()) if entry.get("ts", start) >= start]
        if all("ts" in entry for entry in entries):
            entries.sort(key=lambda entry: entry["ts"])
        return entries


def call_series(entries: Sequence[dict]) -> list[Call]:
    series = []
    for i, entry in enumerate(entries, 1):
        status = entry.get("status", 200)
        state = ("unmetered" if entry.get("unmetered") else "rejected" if entry.get("rejected")
                 else "delivered" if 200 <= status < 300 else "error")
        has_usage = not entry.get("unmetered") and not entry.get("pre_rejected") and any(
            key in entry for key in ("prompt_tokens", "completion_tokens"))
        used = entry.get("prompt_tokens", 0) + entry.get("completion_tokens", 0) if has_usage else None
        series.append((i, used if used or state == "delivered" else None, state))
    return series


def sample_calls(series: list[Call], limit: int) -> list[Call]:
    if len(series) <= limit:
        return series
    if not limit:
        return []
    peak = max(range(len(series)), key=lambda index: series[index][1] or 0)
    if limit == 1:
        return [series[peak]]
    indexes = [index * (len(series) - 1) // (limit - 1) for index in range(limit)]
    if peak not in indexes and limit > 2:
        nearest = min(range(1, limit - 1), key=lambda index: abs(indexes[index] - peak))
        indexes[nearest] = peak
    return [series[index] for index in sorted(indexes)]


def ratio_views(specs: Sequence[dict], results: dict[Path, list[RunResult] | None], root: Path,
                load_tasks: Callable[[Path, Path], list[Task]], clean: Callable[[str], str],
                formal_seeds: set[int]) -> tuple[TaskSet, ...]:
    ledgers: dict[Path, FamilyCalls] = {}

    def attempt_entries(exp: Path, row: RunResult) -> list[dict]:
        path = exp
        source = row.meta.get("source_exp")
        if isinstance(source, str) and source:
            candidate = artifact(root / source, root)
            # combine_exps does not copy attempt sidecars. Public comparison groups keep their IDs.
            if candidate is not None and (candidate / "ledger.jsonl").is_file():
                path = candidate
        ledger = artifact(path / "ledger.jsonl", root)
        if ledger is None:
            return []
        if ledger not in ledgers:
            ledgers[ledger] = FamilyCalls(ledger)
        return ledgers[ledger].attempt(row.run_id)

    def view(row: RunResult, task: Task, exp: Path, small: int, big: int) -> Attempt:
        series = call_series(attempt_entries(exp, row))
        metered = [used for _, used, state in series if state == "delivered" and used is not None]
        maximum = max(metered) if metered else row.meta.get("max_delivered_tokens") or None
        trace, trace_count = trace_steps(row, clean)
        repeat = re.search(r"-r(\d+)$", row.run_id)
        return Attempt(
            row.group, int(repeat[1]) if repeat else 0,
            "infra" if row.error.startswith("infra:") else "pass" if row.success else "fail",
            excerpt(clean(final_line(row, task)), 900), audit_counts(row, task), row.n_calls, row.cost_usd, row.secs,
            row.meta.get("window") or report.group_window(row.group, small, big),
            maximum, max(row.meta.get("unmetered_calls", 0),
                         sum(state == "unmetered" for _, _, state in series)),
            len(series), sample_calls(series, MAX_CALLS),
            row.meta.get("map_tokens") if row.group == "C" else None, trace, trace_count,
        )

    sets = []
    for spec in specs:
        exp = artifact(root / spec["exp"], root)
        if exp is None or formal_location(Path(spec["id"])):
            continue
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
            for task in (load_tasks(exp, root) if rows else [])
            if task.repo_seed not in formal_seeds and task.id in rows
            and any(row.group != "B0" or task.type in QA_TYPES for row in rows[task.id])
        ]
        sets.append(TaskSet(clean(spec["id"]), clean(spec["label"]), small, big, tasks))
    return tuple(sets)


def chart_svg(run: Attempt, series: list[Call], ceiling: int, small: int) -> str:
    """Encode one vertical stroke per call. All groups share the same token axis."""
    left, right, top, bottom = 44, 392, 14, 133
    slot = (right - left) / max(1, run.call_count)
    stroke = min(8, slot * .76)

    def y(tokens: int) -> float:
        return bottom - (bottom - top) * max(0, min(tokens, ceiling)) / ceiling

    paths: dict[str, list[str]] = defaultdict(list)
    for ordinal, used, state in series:
        x = left + (ordinal - .5) * slot
        paths[state].append(f"M{x:.2f} {bottom}V{y(used):.2f}" if used else f"M{x:.2f} {bottom}v-3")
    bars = "".join(f'<path class="call-bar {state}" d="{"".join(points)}" stroke-width="{stroke:.3f}"/>'
                   for state, points in paths.items())
    guides = "".join(
        f'<path class="call-{kind}" d="M{left} {y(value):.2f}H{right}"/>'
        for kind, value in (("small", small), ("window", run.window))
    )
    top_label = (f"{ceiling / 1_000_000:.3g}M" if ceiling >= 1_000_000 else
                 f"{ceiling / 1_000:.3g}K" if ceiling >= 1_000 else str(ceiling))
    return (
        '<svg class="call-chart" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 160" role="img" '
        f'aria-label="{run.group} 每次调用的输入和输出令牌，纵轴上限 {ceiling}">'
        f'<path class="call-axis" d="M{left} {top}V{bottom}H{right}"/>{bars}{guides}'
        f'<text x="{left - 5}" y="{top + 4}" text-anchor="end">{top_label}</text>'
        f'<text x="{left - 5}" y="{bottom + 4}" text-anchor="end">0</text>'
        f'<text x="{right}" y="151" text-anchor="end">{run.call_count} 次</text></svg>'
    )


@dataclass(frozen=True)
class ExportLimits:
    calls: int
    steps: int
    prompt: int
    answer: int


EXPORT_LIMITS = (
    ExportLimits(MAX_CALLS, 64, 4500, 900),
    ExportLimits(100, 32, 2000, 500),
    ExportLimits(32, 16, 800, 250),
    ExportLimits(0, 0, 0, 0),
)


def export_views(sets: tuple[TaskSet, ...], limits: ExportLimits, task_limit: int | None = None) -> list[dict]:
    def export_task(task: TaskView, small: int, big: int) -> dict:
        ceilings: dict[int, int] = defaultdict(lambda: max(small, big))
        for run in task.attempts:
            ceilings[run.repeat] = max(ceilings[run.repeat], run.window, run.max_delivered or 0,
                                       max((used or 0 for _, used, _ in run.series), default=0))
        attempts = []
        for run in task.attempts:
            series = sample_calls(run.series, limits.calls)
            encoded = asdict(run)
            encoded.update(series=series, trace=encoded["trace"][:limits.steps],
                           answer=excerpt(run.answer, limits.answer),
                           chart=chart_svg(run, series, ceilings[run.repeat], small) if series else None)
            attempts.append(encoded)
        return {"id": task.id, "type": task.type, "k": task.k, "prompt": excerpt(task.prompt, limits.prompt),
                "truth": task.truth, "attempts": attempts}

    return [
        {"id": item.id, "label": item.label, "small": item.small, "big": item.big,
         "task_count": len(item.tasks),
         "tasks": [export_task(task, item.small, item.big) for task in item.tasks[:task_limit]]}
        for item in sets
    ]
