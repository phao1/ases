"""Build the self-contained ASES portal and its optional Markdown design chapter."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from html import escape
from math import ceil, floor, log10
from os import SEEK_END
from pathlib import Path
from statistics import fmean, median
from unicodedata import east_asian_width
from urllib.parse import quote

# The interpreter can belong to another worktree's editable installation.
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "src"))

from ases.bench import report
from ases.bench.schema import QA_TYPES, RunResult, Task, read_results, read_tasks
from ases.call_chart import call_series
from ases.ledger import Ledger
from ases.platform import atomic_write_text

import portal_comparison as task_compare
import portal_jobs
import portal_showcase
from portal_language import PlainText, display_content, name_markup, window_phrase
import portal_views as views


EMPTY = "数据未在本机生成"
SECOND_GROUPS = ("B", "B0", "A", "C1")
EPSILON = 0.03
PORTAL = Path("docs/portal")
DEFAULT_OUT = PORTAL / "index.html"
SOURCE_ROOT = SCRIPT_DIR.parent
ASSETS = SCRIPT_DIR / "portal_ui"
SNAPSHOT_LIMIT = 1_500_000

PRIVATE_FIELD = re.compile(
    r"""\b(?:[\w-]*balance[\w-]*|(?:[\w-]*[_-])?api[ _-]?key|model[_-]?key|access[_-]?token|authorization)
        ["']?\s*[:=]\s*
        (?:"[^"]*"|'[^']*'|\{[^}]*\}|\[[^\]]*\]|(?:Bearer\s+|(?:[A-Z]{3}|[$¥€£])\s+(?=[+-]?\d))?
        [^\s,;；]*)""",
    re.IGNORECASE | re.VERBOSE,
)
API_KEY = re.compile(r"\b(?:sk-[\w-]*|Bearer[ \t]+[\w./+=-]+)", re.IGNORECASE)
EMAIL = re.compile(r"[\w.+%-]+@(?:[\w-]+\.)+[\w-]+")
HOME_PATH = re.compile(r"""(?:/(?:home|Users|root)/|[a-z]:\\Users\\|~/)[^\s<>"']*""", re.IGNORECASE)
TIMESTAMP = r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
WATCHER_LINE = re.compile(rf"^(?:\[({TIMESTAMP})\]|({TIMESTAMP}))\s+(.*)$")


@dataclass(frozen=True)
class Outcome:
    runs: int
    successes: int
    rate: float | None


@dataclass(frozen=True)
class Comparison:
    second: str
    pairs: int = 0
    rate_c: float | None = None
    rate_second: float | None = None
    both: int = 0
    neither: int = 0
    first_only: int = 0
    second_only: int = 0
    delta: float | None = None
    ci: tuple[float, float] | None = None
    sign_p: float | None = None
    verdict: str = "no pairs"


@dataclass(frozen=True)
class GroupMetrics:
    group: str
    outcome: Outcome
    per_type: dict[str, Outcome]
    median_usd: float | None
    mean_usd: float | None
    mean_tokens: float | None
    mean_calls: float | None
    mean_seconds: float | None
    valid_runs: int
    token_runs: int
    window: int
    usage: report.WindowUsage
    infra: int


# Where each truth item of a whole-repository audit ended up, from `ases fidelity` (offline).
FUNNEL_STAGES = (
    ("final", "写进答案", "funnel-final"),
    ("retained_not_final", "最后没写进答案", "funnel-dropped"),
    ("handoff_loss", "交接中丢失", "funnel-handoff"),
    ("visible_not_surfaced", "看到没认出", "funnel-missed"),
    ("never_visible", "没看到", "funnel-unseen"),
    ("unknown", "旧记录无法细分", "funnel-unknown"),
)
FUNNEL_TYPE = "T6"
FUNNEL_HIDDEN = frozenset({"Cv1", "C1v1"})  # historical versions stay out of the default views
FUNNEL_PHRASES = {"retained_not_final": "看到了但最后没写进答案", "handoff_loss": "在交接中丢失",
                  "visible_not_surfaced": "看到了没认出", "never_visible": "没看到",
                  "unknown": "旧记录无法细分"}


@dataclass(frozen=True)
class Funnel:
    group: str
    items: int
    counts: dict[str, int]
    extras: int
    runs: int


@dataclass(frozen=True)
class RatioMetrics:
    id: str
    label: str
    exp: str
    small: int
    big: int
    repo_tokens: int | None
    task_types: tuple[str, ...]
    groups: tuple[GroupMetrics, ...]
    comparisons: tuple[Comparison, ...]
    b0_prompt_tokens: int | None
    crosses_window: bool | None
    cost_ratio: float | None
    fidelity: tuple[Funnel, ...] = ()




@dataclass(frozen=True)
class Experiment:
    path: str
    rows: int | None
    ok: int | None
    failed: int | None
    infra: int | None
    ledger_usd: float | None


@dataclass(frozen=True)
class Watcher:
    timestamp: str
    status: str


@dataclass(frozen=True)
class RoadmapItem:
    item: str
    state: str
    cost_usd: float | None
    note: str


@dataclass(frozen=True)
class CodexTask:
    id: str
    title: str
    state: str


@dataclass(frozen=True)
class ScaleSmoke:
    label: str
    tokens: int
    files: int
    regions: int
    index_s: float
    region_directory_tokens: int


@dataclass(frozen=True)
class Estimate:
    item: str
    usd: float


@dataclass(frozen=True)
class Snapshot:
    generated_at: str
    goal: str
    budget_usd: float | None
    tests_passing: int | None
    spend_usd: float | None
    ratios: tuple[RatioMetrics, ...]
    experiments: tuple[Experiment, ...]
    watcher: Watcher | None
    roadmap: tuple[RoadmapItem, ...]
    codex_tasks: tuple[CodexTask, ...]
    scale_smoke: tuple[ScaleSmoke, ...]
    cost_estimates: tuple[Estimate, ...]
    reports: tuple[str, ...]
    task_comparisons: tuple[task_compare.TaskSet, ...]
    launched_jobs: tuple[portal_jobs.LaunchedJob, ...]
    showcase: dict


def public_text(text: str, root: Path) -> str:
    text = text.replace(f"{root.as_posix()}/", "")
    for private in (PRIVATE_FIELD, API_KEY, EMAIL, HOME_PATH):
        text = private.sub("", text)
    return text.strip()


def public_path(path: Path, root: Path) -> str:
    path = path.resolve()
    relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
    return public_text(relative, root)


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def load_rows(path: Path, root: Path) -> list[RunResult] | None:
    results = task_compare.artifact(path / "results.jsonl", root)
    if results is None:
        return None
    try:
        return list(report.latest_results(read_results(results)).values())
    except FileNotFoundError:
        return None


def load_tasks(exp: Path, root: Path) -> list[Task]:
    config = task_compare.artifact(exp / "exp.json", root)
    location = read_json(config).get("tasks") if config is not None else None
    if not isinstance(location, str) or not location:
        return []
    for candidate in (exp / location, root / location):
        path = task_compare.artifact(candidate, root)
        if path is not None and path.is_file():
            return read_tasks(path)
    return []


def read_watcher(path: Path, root: Path) -> Watcher | None:
    try:
        with path.open("rb") as file:
            end = file.seek(0, SEEK_END)
            tail = b""
            while end:
                start = max(0, end - 4096)
                file.seek(start)
                tail = file.read(end - start) + tail
                _, found, last = tail.removesuffix(b"\n").rpartition(b"\n")
                if found or not start:
                    break
                end = start
            else:
                return None
    except FileNotFoundError:
        return None
    match = WATCHER_LINE.fullmatch(last.decode("utf-8", errors="replace").rstrip())
    if not match:
        return None
    bracketed, bare, status = match.groups()
    status = re.sub(r"^(?:waiting|status)\s*:\s*", "", status, flags=re.IGNORECASE)
    status = " ".join(public_text(status, root).split()).strip(" ,;，；")
    return Watcher(bracketed or bare, status)


def total_spend(root: Path) -> float | None:
    if not (root / "runs").is_dir():
        return None
    # Keep spend.py's directory selection and full precision without changing its CLI.
    command = "import runpy, sys\nprint(runpy.run_path(sys.argv[1])['total'])"
    result = subprocess.run([sys.executable, "-c", command, str(SCRIPT_DIR / "spend.py")],
                            cwd=root, capture_output=True, text=True, check=True, encoding="utf-8")
    lines = result.stdout.splitlines()
    return float(lines[-1]) if len(lines) > 2 else None  # A ledger line precedes the two summaries.


def outcome(rows: Sequence[RunResult]) -> Outcome:
    scored = [row for row in rows if row.success is not None]
    successes = sum(row.success is True for row in scored)
    return Outcome(len(scored), successes, successes / len(scored) if scored else None)


def compare(tasks: Sequence[Task], rows: Sequence[RunResult]) -> tuple[Comparison, ...]:
    scores: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row.success is not None:
            scores[row.group][row.task_id].append(row.success)
    comparisons = []
    for second in SECOND_GROUPS:
        common = sorted(task.id for task in tasks if task.id in scores["C"] and task.id in scores[second]
                        and (second != "B0" or task.type in QA_TYPES))
        if not common:
            comparisons.append(Comparison(second))
            continue
        a = [fmean(scores["C"][key]) for key in common]
        b = [fmean(scores[second][key]) for key in common]
        deltas = [first - other for first, other in zip(a, b)]
        lo, hi = report.bootstrap_interval([deltas], seed=0, n_boot=2000)
        both = sum(first >= 0.5 and other >= 0.5 for first, other in zip(a, b))
        neither = sum(first < 0.5 and other < 0.5 for first, other in zip(a, b))
        only_c = sum(first >= 0.5 > other for first, other in zip(a, b))
        only_second = sum(other >= 0.5 > first for first, other in zip(a, b))
        rate_c, rate_second = fmean(a), fmean(b)
        verdict = report.comparison_verdict(len(common), report.MIN_PAIRS, lo, hi, EPSILON,
                                            rate_c, rate_second)
        comparisons.append(Comparison(second, len(common), rate_c, rate_second, both, neither,
                                      only_c, only_second, fmean(deltas), (lo, hi),
                                      report._sign_test(only_c, only_second), verdict))
    return tuple(comparisons)


def total_tokens(row: RunResult, entries: list[dict]) -> int | None:
    if row.meta.get("unmetered_calls") or any(entry.get("unmetered") for entry in entries):
        return None
    # Entries exclude zero-cost upstream failures (e.g. HTTP 402) that old result rows still count.
    if 0 < len(entries) <= row.n_calls:
        calls = call_series(entries)
        if all(used is not None or state != "delivered" for _, used, state in calls):
            return sum(used or 0 for _, used, _ in calls)
    prompt = row.meta.get("prompt_tokens_total")
    completion = row.meta.get("completion_tokens_total")
    if isinstance(prompt, int) and isinstance(completion, int):
        return prompt + completion
    return None


def group_metrics(group: str, rows: list[RunResult], task_types: dict[str, str], window: int,
                  infra: int, tokens: dict[str, int | None],
                  calls: dict[str, int] | None = None) -> GroupMetrics:
    by_task: dict[str, list[RunResult]] = defaultdict(list)
    by_type: dict[str, list[RunResult]] = defaultdict(list)
    for row in rows:
        by_task[row.task_id].append(row)
        if row.task_id in task_types:
            by_type[task_types[row.task_id]].append(row)

    def per_task(metric: Callable[[RunResult], float | None]) -> list[float]:
        return [fmean(values) for reps in by_task.values()
                if (values := [value for row in reps if (value := metric(row)) is not None])]

    def mean(values: Sequence[float]) -> float | None:
        return fmean(values) if values else None

    costs = per_task(lambda row: row.cost_usd)
    return GroupMetrics(group, outcome(rows),
                        {kind: outcome(reps) for kind, reps in by_type.items()},
                        median(costs) if costs else None, mean(costs), mean(per_task(lambda row: tokens[row.run_id])),
                        mean(per_task(lambda row: (calls or {}).get(row.run_id, row.n_calls))), mean(per_task(lambda row: row.secs)), len(rows),
                        sum(tokens[row.run_id] is not None for row in rows),
                        window, report.window_usage(rows, window), infra)


def ratio_metrics(spec: dict, rows: list[RunResult], tasks: list[Task], root: Path, glossary: dict,
                  ledger: task_compare.AttemptLedgers) -> RatioMetrics:
    exp = spec["exp"]
    task_types = {task.id: task.type for task in tasks}
    valid, infra = report.split_infra(rows)
    grouped: dict[str, list[RunResult]] = defaultdict(list)
    infra_counts: dict[str, int] = defaultdict(int)
    for row in valid:
        grouped[row.group].append(row)
    for row in infra:
        infra_counts[row.group] += 1
    small, big = spec["small"], spec["big"]
    attempts = {row.run_id: ledger.attempt(exp, row)[2] for row in valid}
    tokens = {row.run_id: total_tokens(row, attempts[row.run_id]) for row in valid}
    calls = {run_id: len(entries) for run_id, entries in attempts.items() if entries}
    groups = [group_metrics(group, grouped[group], task_types, spec[glossary["groups"][group]["window"]],
                            infra_counts[group], tokens, calls)
              for group in task_compare.GROUPS if group in grouped or group in infra_counts]
    medians = {group.group: group.median_usd for group in groups}
    c, b = medians.get("C"), medians.get("B")
    prompt_range, _ = report.cross_window(valid, small, big)
    actual = prompt_range[1] if prompt_range else None
    estimates = {task.repo_tokens for task in tasks if task.repo_tokens}
    return RatioMetrics(spec["id"], spec["label"], public_path(exp, root), small, big,
                        spec.get("repo_tokens") or (next(iter(estimates)) if len(estimates) == 1 else None),
                        tuple(sorted(set(task_types.values()))), tuple(groups), compare(tasks, valid),
                        actual, small < actual <= big if actual is not None else None,
                        c / b if c is not None and b else None,
                        fidelity_funnels(exp, root, tasks, [group.group for group in groups]))


def fidelity_funnels(exp: Path, root: Path, tasks: Sequence[Task], groups: Sequence[str]) -> tuple[Funnel, ...]:
    path = task_compare.artifact(exp / "fidelity.json", root)
    if path is None:
        return ()
    public = {task.id for task in tasks if task.type == FUNNEL_TYPE}
    totals: dict[str, dict[str, int]] = {}
    for run in read_json(path).get("runs", {}).values():
        if (run.get("task_type") != FUNNEL_TYPE or run.get("task_id") not in public
                or run.get("group") not in groups or run.get("group") in FUNNEL_HIDDEN):
            continue
        total = totals.setdefault(run["group"], defaultdict(int))
        total["items"] += run["truth_items"]
        total["runs"] += 1
        total["final"] += run["funnel"]["s4"] or 0
        total["extras"] += run.get("final_extra_count", 0)
        for key, value in run["losses"].items():
            total[key] += value
    return tuple(Funnel(group, total["items"], {key: total[key] for key, _, _ in FUNNEL_STAGES}, total["extras"],
                        total["runs"])
                 for group in groups if (total := totals.get(group)) and total["items"])


def experiment_metrics(exp: Path, rows: list[RunResult] | None, root: Path) -> Experiment:
    ledger = exp / "ledger.jsonl"
    cost = Ledger(ledger).total_cost() if ledger.is_file() else None
    path = public_path(exp, root)
    if rows is None:
        return Experiment(path, None, None, None, None, cost)
    valid, infra = report.split_infra(rows)
    scores = outcome(valid)
    return Experiment(path, len(rows), scores.successes, scores.runs - scores.successes, len(infra), cost)


def collect(root: Path, now: datetime, glossary: dict) -> Snapshot:
    status = read_json(root / PORTAL / "status.json")
    local_status = read_json(SOURCE_ROOT / PORTAL / "status.json")
    experiment_paths = [path for loc in status.get("experiments", [])
                        if (path := task_compare.artifact(root / loc, root)) is not None]
    runs = root / "runs"
    imported = runs / "imported"
    restored: dict[Path, list[Path]] = defaultdict(list)
    if not imported.is_symlink():
        for candidate in sorted(imported.rglob("exp.json")):
            if candidate.is_symlink() or any(part.startswith(".ases-import-") for part in candidate.parts):
                continue
            path = task_compare.artifact(candidate, root)
            if path is not None and path.is_file():
                experiment_paths.append(path.parent)
                relative = candidate.parent.relative_to(imported).parts[1:]
                if relative:
                    restored[runs.joinpath(*relative)].append(path.parent)
    experiment_paths = list(dict.fromkeys(experiment_paths))
    sources = status.get("ratios", []) + status.get("task_comparisons", local_status.get("task_comparisons", []))
    specs = []
    for spec in sources:
        named = glossary["rounds"].get(spec["id"])
        exp = task_compare.artifact(root / spec["exp"], root)
        if not named or exp is None or spec["id"] == "launched":
            continue
        alternatives = restored.get(exp, [])
        if not (exp / "results.jsonl").is_file() and len(alternatives) == 1:
            exp = alternatives[0]
        config_path = task_compare.artifact(exp / "exp.json", root)
        config = read_json(config_path) if config_path is not None else {}
        window = {size: config.get(f"{size}_window") or spec.get(size) or named[size]
                  for size in ("small", "big")}
        specs.append(spec | window | {"label": named["name"], "exp": exp})
    results = {exp: load_rows(exp, root) for exp in set(experiment_paths) | {spec["exp"] for spec in specs}}
    formal_seeds = set(read_json(SOURCE_ROOT / "bench/protocols/ecc-v1.json")["seeds"])
    public_results, public_tasks = {}, {}
    for exp in {spec["exp"] for spec in specs}:
        tasks = load_tasks(exp, root)
        excluded = {task.id for task in tasks if task.repo_seed in formal_seeds
                    or task.type not in glossary["task_types"]}
        public_tasks[exp] = [task for task in tasks if task.id not in excluded]
        public_results[exp] = [row for row in results[exp] or ()
                               if row.task_id not in excluded and row.group in glossary["groups"]]
    ledger = task_compare.AttemptLedgers(root)

    def clean(value: str) -> str:
        return public_text(value, root)

    showcase = portal_showcase.build_showcase(
        root,
        (portal_showcase.Experiment(spec["exp"], spec["id"], spec["small"], spec["big"], spec.get("repo_tokens"),
                                    public_tasks[spec["exp"]], public_results[spec["exp"]]) for spec in specs),
        SOURCE_ROOT / "bench/data/synthdocs/dev/tasks.jsonl", formal_seeds, ledger,
        read_json(SOURCE_ROOT / PORTAL / "showcase.json"), clean,
    )
    return Snapshot(
        generated_at=now.isoformat(), goal=clean(status.get("goal", "")),
        budget_usd=status.get("budget_usd"), tests_passing=status.get("tests_passing"),
        spend_usd=total_spend(root),
        ratios=tuple(ratio_metrics(spec, public_results[spec["exp"]], public_tasks[spec["exp"]], root, glossary, ledger)
                     for spec in specs),
        experiments=tuple(experiment_metrics(exp, results[exp], root) for exp in experiment_paths),
        watcher=read_watcher(root / status.get("watcher_log", "runs/resume_when_funded.log"), root),
        roadmap=tuple(RoadmapItem(clean(item["item"]), clean(item["state"]), item.get("cost_usd"),
                                  clean(item.get("note", ""))) for item in status.get("roadmap", [])),
        codex_tasks=tuple(CodexTask(clean(item["id"]), clean(item["title"]), clean(item["state"]))
                          for item in status.get("codex_tasks", [])),
        scale_smoke=tuple(ScaleSmoke(clean(item["label"]), item["tokens"], item["files"], item["regions"],
                                     item["index_s"], item["region_directory_tokens"])
                          for item in status.get("scale_smoke", [])),
        cost_estimates=tuple(Estimate(clean(item["item"]), item["usd"])
                             for item in status.get("cost_estimates", [])),
        reports=tuple(path.name for path in sorted((root / "docs/results").glob("*.md"))
                      if path.is_file() and clean(path.name) == path.name),
        task_comparisons=task_compare.ratio_views(specs, public_results, public_tasks, ledger, glossary, clean),
        launched_jobs=portal_jobs.launched_jobs(root, glossary, clean),
        showcase=showcase,
    )


LIGHT = """
  color-scheme: light;
  --surface: #ffffff; --page: #f9f9f9; --ink: #191919; --secondary-ink: #666666;
  --grid: #e7e7e7; --axis: #c2c2c2; --accent: #257de0; --accent-track: #cce3fd;
  --de-emphasis: #b4b4b4; --border: rgba(11,11,11,0.10);
"""
DARK = """
  color-scheme: dark;
  --surface: #191919; --page: #0b0b0b; --ink: #efefef; --secondary-ink: #9c9c9c;
  --grid: #303030; --axis: #474747; --accent: #338ced; --accent-track: #0e3d7e;
  --de-emphasis: #5e5e5e; --border: rgba(255,255,255,0.10);
"""
STYLES = f"""
:root, :root[data-theme="light"] {{{LIGHT}}}
@media (prefers-color-scheme: dark) {{ :root:where(:not([data-theme="light"])) {{{DARK}}} }}
:root[data-theme="dark"] {{{DARK}}}
""" + """
:root { --good: #0aac23; --warning: #fbb315; --serious: #f18a59; --critical: #dc3c3d; }
* { box-sizing: border-box; }
body {
  margin: 0; color: var(--ink); background: var(--page);
  font: 1rem/1.55 system-ui, -apple-system, "Segoe UI", "PingFang SC", "Noto Sans CJK SC", sans-serif;
}
.page { width: min(100%, 79rem); margin: auto; padding: 2.5rem clamp(1rem, 3.2vw, 2.5rem) 2rem; }
header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 1rem; }
header > div { flex: 1 1 30rem; }
h1, h2, h3, p { margin: 0; }
h1 { font-size: clamp(2rem, 4vw, 3rem); line-height: 1.1; }
h2 { margin-bottom: .75rem; font-size: 1.5rem; }
h3 { margin-bottom: .75rem; font-size: 1.1rem; }
.goal { margin-top: .8rem; }
.generated { display: block; margin-top: .45rem; color: var(--secondary-ink); font-size: .875rem; }
button {
  min-height: 2.5rem; padding: .35rem .85rem; border: 1px solid var(--border); border-radius: .5rem;
  background: var(--surface); color: var(--ink); font: inherit; cursor: pointer;
}
.hero-value { display: block; font-size: clamp(3rem, 7vw, 5rem); line-height: 1.03; font-weight: 750; }
.hero-caption { display: block; margin-top: .45rem; font-size: 1rem; }
.section { margin-top: 2.2rem; }
.grid { display: grid; gap: .85rem; align-items: start; }
.kpis { grid-template-columns: repeat(5, minmax(0, 1fr)); margin-top: .85rem; align-items: stretch; }
.multiples { grid-template-columns: repeat(auto-fit, minmax(min(100%, 22rem), 1fr)); }
.type-panels { grid-template-columns: minmax(0, 1fr); }
.two-columns { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.card {
  margin: 0; min-width: 0; padding: 1rem; border: 1px solid var(--border); border-radius: .85rem;
  background: var(--surface);
}
figure.hero { margin-top: 1.5rem; padding: clamp(1rem, 3vw, 2.25rem); }
.stat { display: block; margin-top: .2rem; font-size: 1.65rem; font-weight: 700; line-height: 1.24; }
.stat-label { display: block; color: var(--secondary-ink); font-weight: 600; font-size: .875rem; }
.stat-note { display: block; margin-top: .35rem; font-size: .875rem; }
figcaption > strong { display: block; }
.takeaway { display: block; margin-top: .25rem; color: var(--secondary-ink); font-size: .875rem; }
.empty { margin-top: .55rem; color: var(--secondary-ink); font-size: .875rem; }
.plot { margin-top: .75rem; overflow-x: auto; }
.chart {
  display: block; width: 100%; min-width: var(--plot-width); max-width: calc(1.2 * var(--plot-width));
  height: auto; margin-inline: auto;
}
.chart text { fill: var(--ink); }
.chart .axis-label { fill: var(--secondary-ink); font-variant-numeric: tabular-nums; }
.grid-line, .axis-line, .margin-line, .ci-line, .dot { vector-effect: non-scaling-stroke; }
.grid-line, .axis-line, .margin-line { stroke-width: 1px; }
.grid-line { stroke: var(--grid); }
.axis-line { stroke: var(--axis); }
.margin-line { stroke: var(--secondary-ink); }
.ci-line { stroke: var(--accent); stroke-width: 2px; stroke-linecap: round; }
.dot { fill: var(--accent); stroke: var(--surface); stroke-width: 2px; }
.bar-accent { fill: var(--accent); }
.bar-muted { fill: var(--de-emphasis); }
.hit { fill: transparent; }
.hit:focus-visible { outline: none; stroke: var(--ink); stroke-width: 2px; vector-effect: non-scaling-stroke; }
:focus-visible { outline: 2px solid var(--ink); outline-offset: 2px; }
.state { display: inline-flex; gap: .35em; align-items: baseline; white-space: nowrap; }
.state-mark { color: var(--tone); font-weight: 700; }
.chart .state-mark { fill: var(--tone); }
.good { --tone: var(--good); }
.warning { --tone: var(--warning); }
.critical { --tone: var(--critical); }
.running { --tone: var(--accent); }
.todo { --tone: var(--de-emphasis); }
.meter {
  display: flex; align-items: center; min-width: 24px; min-height: 24px;
  --meter-fill: var(--accent); --meter-track: var(--accent-track);
}
.meter-muted { --meter-fill: var(--de-emphasis); --meter-track: var(--grid); }
.meter-warning {
  --meter-fill: var(--warning); --meter-track: color-mix(in srgb, var(--warning) 25%, var(--surface));
}
.meter-critical { --meter-fill: var(--critical); }
.meter-track {
  display: block; width: 100%; height: 8px; border-radius: 4px; overflow: hidden;
  background: var(--accent-track); background: var(--meter-track);
}
.meter-fill { display: block; width: var(--fill); height: 100%; border-radius: 4px; background: var(--meter-fill); }
.cell-meter { display: flex; gap: .55rem; align-items: center; }
.cell-meter .meter { flex: 1 0 2.5rem; }
.window-list, .roadmap, .codex { padding: 0; margin: .5rem 0 0; list-style: none; }
.window-list > li + li, .roadmap > li + li, .codex > li + li { border-top: 1px solid var(--grid); }
.window-list > li, .roadmap > li, .codex > li { padding: .6rem 0; }
.row-heading { display: flex; justify-content: space-between; flex-wrap: wrap; gap: .15rem .7rem; }
.window-label, .note, .watcher, .cross-window { font-size: .875rem; }
.note { color: var(--secondary-ink); margin-top: .2rem; }
.cross-window, .watcher { border-top: 1px solid var(--grid); padding-top: .7rem; margin-top: .7rem; }
.watcher time { color: var(--secondary-ink); margin-inline-end: .55rem; }
.estimates { margin-top: 1.2rem; }
details { margin-top: .65rem; }
summary { cursor: pointer; color: var(--secondary-ink); font-size: .875rem; }
.table-scroll { overflow-x: auto; }
details .table-scroll, figure > .table-scroll { margin-top: .55rem; }
table { width: 100%; border-collapse: collapse; font-size: .875rem; text-align: left; }
th, td { padding: .45rem .5rem; border-bottom: 1px solid var(--grid); font-variant-numeric: tabular-nums; }
thead th { color: var(--secondary-ink); white-space: nowrap; }
tbody th { font-weight: 600; }
tbody td { white-space: nowrap; }
tbody tr:last-child > * { border-bottom: 0; }
td.empty { white-space: normal; }
footer { display: flex; flex-wrap: wrap; gap: .5rem 1.15rem; margin-top: 2.2rem; font-size: .875rem; }
footer a { color: var(--ink); text-underline-offset: .2em; }
.tooltip {
  position: fixed; z-index: 2; pointer-events: none; max-width: min(21rem, calc(100vw - 1rem));
  padding: .55rem .75rem; border: 1px solid var(--border); border-radius: .5rem;
  background: var(--surface); color: var(--ink); box-shadow: 0 4px 16px var(--border);
  font-size: .875rem; overflow-wrap: anywhere;
}
.tooltip strong, .tooltip span { display: block; }
@media (min-width: 760px) and (max-width: 1020px) {
  .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 759.98px) {
  .grid { grid-template-columns: minmax(0, 1fr); }
  .page { padding-top: 1.5rem; }
}
""" + f"""
@media print {{
  :root, :root[data-theme] {{{LIGHT}}}
  body {{ background: var(--surface); print-color-adjust: exact; -webkit-print-color-adjust: exact; }}
  #theme-toggle, .tooltip {{ display: none; }}
  .page {{ width: 100%; padding: 0; }}
  .plot, .table-scroll {{ overflow: visible; }}
  .chart {{ min-width: 0; }}
  .card {{ break-inside: avoid; }}
}}
"""

SCRIPT = """
(() => {
  const root = document.documentElement;
  const button = document.getElementById('theme-toggle');
  const media = matchMedia('(prefers-color-scheme: dark)');
  try {
    const saved = localStorage.getItem('ases-portal-theme');
    if (saved === 'light' || saved === 'dark') root.dataset.theme = saved;
  } catch {}
  const dark = () => root.dataset.theme === 'dark' || (root.dataset.theme === 'auto' && media.matches);
  const label = () => { button.textContent = dark() ? '切换为浅色' : '切换为深色'; };
  label();
  media.addEventListener('change', label);
  button.addEventListener('click', () => {
    root.dataset.theme = dark() ? 'light' : 'dark';
    label();
    try { localStorage.setItem('ases-portal-theme', root.dataset.theme); } catch {}
  });
})();
"""


State = tuple[str, str, str]
VERDICTS: dict[str, State] = {
    "non-inferior": ("good", "✓", "不比对手差"),
    "inferior": ("critical", "✗", "比对手差"),
    "inconclusive": ("warning", "?", "暂不能判断"),
    "insufficient pairs": ("warning", "?", "题数太少"),
    "uninformative": ("warning", "?", "未拉开差距"),
    "no pairs": ("warning", "?", "没有同做的题"),
}
ROADMAP_STATES: dict[str, State] = {
    "done": ("good", "✓", "已完成"),
    "running": ("running", "◔", "进行中"),
    "blocked": ("warning", "⏸︎", "受阻"),
    "todo": ("todo", "○", "待开始"),
    "merged": ("good", "✓", "已合并"),
    "review-passed": ("good", "✓", "评审通过"),
}
UNKNOWN_STATE = ("warning", "?", "状态未知")
FONT_SIZE = 14


def html(value: object) -> str:
    return escape(str(value))


def count(value: int | None) -> str:
    return f"{value:,}" if value is not None else "—"


def usd(value: float | None, digits: int = 4) -> str:
    return f"${value:,.{digits}f}" if value is not None else "—"


def percent(value: float | None) -> str:
    return f"{value:.0%}" if value is not None else "—"


def pp(value: float) -> str:
    return f"{100 * value:+.1f}"


def rates(value: Outcome) -> str:
    return f"{percent(value.rate)}（{value.successes}/{value.runs}）" if value.runs else "—"


def interval(values: tuple[float, float] | None) -> str:
    return f"[{pp(values[0])}, {pp(values[1])}]" if values is not None else "—"


def state_html(state: State) -> str:
    tone, icon, label = state
    return f'<span class="state"><span class="state-mark {tone}" aria-hidden="true">{icon}</span>{label}</span>'


def empty() -> str:
    return f'<p class="empty">{EMPTY}</p>'


def table(headers: Sequence[str], rows: Iterable[Sequence[str]], *, markup_headers: bool = False) -> str:
    """The caller supplies escaped text or markup for each cell."""
    head = "".join(f'<th scope="col">{value if markup_headers else html(value)}</th>' for value in headers)
    body = "".join(
        f'<tr><th scope="row">{first}</th>' + "".join(f"<td>{cell}</td>" for cell in rest) + "</tr>"
        for first, *rest in rows
    ) or f'<tr><td class="empty" colspan="{len(headers)}">{EMPTY}</td></tr>'
    return f'<div class="table-scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def table_view(content: str) -> str:
    return f'<details><summary>表格视图</summary>{content}</details>'


def figure(title: str, takeaway: str, content: str, data_table: str) -> str:
    return (f'<figure class="card"><figcaption><strong>{html(title)}</strong>'
            f'<span class="takeaway">{html(takeaway)}</span></figcaption>{content}{table_view(data_table)}</figure>')


def tooltip_attrs(value: str, label: str) -> str:
    return (f'tabindex="0" role="img" aria-label="{html(f"{value}，{label}")}" '
            f'data-value="{html(value)}" data-label="{html(label)}"')


def meter(value: float, value_text: str, label: str, tone: str = "") -> str:
    fill = min(1.0, max(0.0, value)) * 100
    return (f'<span class="meter {tone}" {tooltip_attrs(value_text, label)}>'
            f'<span class="meter-track" aria-hidden="true"><span class="meter-fill" style="--fill:{fill:.4f}%">'
            '</span></span></span>')


def label_width(value: str) -> int:
    return ceil(FONT_SIZE * sum(1 if east_asian_width(char) in {"F", "W"} else 0.6 for char in value)) + 4


def svg_text(x: float, y: float, value: str, *, anchor: str = "start", css: str = "") -> str:
    return (f'<text x="{x:.2f}" y="{y:.2f}" font-size="{FONT_SIZE}" text-anchor="{anchor}" '
            f'dominant-baseline="middle" class="{css}">{html(value)}</text>')


def line(x1: float, y1: float, x2: float, y2: float, css: str) -> str:
    return f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" class="{css}"/>'


def hit(x: float, y: float, width: float, value: str, label: str) -> str:
    return (f'<rect class="hit" x="{x:.2f}" y="{y - 12}" width="{width:.2f}" height="24" '
            f'rx="3" {tooltip_attrs(value, label)}/>')


def plot(width: int, height: int, label: str, shapes: Iterable[str]) -> str:
    return (f'<div class="plot"><svg class="chart" xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 {width} {height}" style="--plot-width:{width}px" role="group" '
            f'aria-label="{html(label)}">{"".join(shapes)}</svg></div>')


@dataclass(frozen=True)
class Bar:
    name: str
    value: float | None
    value_text: str
    label: str
    accent: bool
    code: str = ""


@dataclass(frozen=True)
class BarLayout:
    left: int
    span: int
    width: int


def bar_layout(bars: Sequence[Bar], ticks: Sequence[tuple[float, str]]) -> BarLayout:
    tick_width = max(label_width(label) for _, label in ticks)
    left = max(max((label_width(f"{bar.name} {bar.code}") + 14 for bar in bars), default=0), tick_width // 2 + 4)
    tail = max(tick_width // 2, max((label_width(bar.value_text) for bar in bars), default=0)) + 9
    span = max(320 - left - tail, (len(ticks) - 1) * (tick_width + 4))
    return BarLayout(left, span, left + span + tail)


def bars_svg(bars: Sequence[Bar], ticks: Sequence[tuple[float, str]], layout: BarLayout, label: str) -> str:
    left, span, width = layout.left, layout.span, layout.width
    top, row_step = 5, 26
    bottom = top + row_step * len(bars)
    domain = ticks[-1][0]
    shapes = []
    for value, tick in ticks:
        x = left + span * value / domain
        shapes.append(line(x, top, x, bottom, "axis-line" if value == 0 else "grid-line"))
        shapes.append(svg_text(x, bottom + 15, tick, anchor="middle", css="axis-label"))
    shapes.append(line(left, bottom, left + span, bottom, "axis-line"))
    for i, bar in enumerate(bars):
        y = top + i * row_step + row_step // 2
        name = svg_text(left - 9, y, bar.name, anchor="end")
        if bar.code:
            name = name.replace("</text>", f' <tspan class="svg-code-tag">{html(bar.code)}</tspan></text>')
        shapes.append(name)
        length = span * (bar.value or 0) / domain
        end = left + length
        if length > 0:
            r = min(4, length)
            path = (f"M {left},{y - 8} H {end - r:.2f} Q {end:.2f},{y - 8} {end:.2f},{y - 8 + r:.2f} "
                    f"V {y + 8 - r:.2f} Q {end:.2f},{y + 8} {end - r:.2f},{y + 8} H {left} Z")
            css = "bar-accent" if bar.accent else "bar-muted"
            shapes.append(f'<path class="{css}" d="{path}"/>')
        room = label_width(bar.value_text)
        # Value at the bar tip for every bar (consistent reading; the layout reserves the tail).
        value_x = end + 6
        shapes.append(svg_text(value_x, y, bar.value_text, css="bar-label"))
        if bar.value is not None:
            shapes.append(hit(left, y, max(24, length, value_x + room - left), bar.value_text, bar.label))
    return plot(width, bottom + 27, label, shapes)


def comparison_name(comparison: Comparison, glossary: dict) -> str:
    groups = glossary["groups"]
    return f'{groups["C"]["name"]} 对 {groups[comparison.second]["name"]}'


def comparison_rows(ratios: Sequence[RatioMetrics]) -> list[tuple[RatioMetrics, Comparison]]:
    # A comparison with no paired tasks (e.g. a group not run on that set) is omitted, not shown as 无信息.
    return [(ratio, comparison) for ratio in ratios for comparison in ratio.comparisons if comparison.pairs]


def comparison_table(rows: Sequence[tuple[RatioMetrics, Comparison]], glossary: dict) -> str:
    return table(("轮次", "比较", "一起做过的题", "成功率（前者 / 后者）", "都做对", "都做错", "仅前者做对", "仅后者做对",
                  "差距（百分点）", "95% 区间（百分点）", "p 值", "结论"), (
        (name_markup(glossary, "rounds", ratio.id),
         f'{name_markup(glossary, "groups", "C")} 对 {name_markup(glossary, "groups", comp.second)}', count(comp.pairs),
         f"{percent(comp.rate_c)} / {percent(comp.rate_second)}",
         count(comp.both), count(comp.neither), count(comp.first_only), count(comp.second_only),
         pp(comp.delta) if comp.delta is not None else "—", interval(comp.ci),
         f"{comp.sign_p:.2f}" if comp.sign_p is not None else "—", state_html(VERDICTS[comp.verdict]))
        for ratio, comp in rows
    ))


def hero(ratios: Sequence[RatioMetrics], glossary: dict) -> str:
    largest = max(ratios, key=lambda ratio: (ratio.big / ratio.small, ratio.big, ratio.comparisons[0].pairs > 0),
                  default=None)
    value, caption, rows = "—", EMPTY, []
    if largest and (comparison := largest.comparisons[0]).delta is not None:
        value = f"{pp(comparison.delta)} 个百分点"
        groups = glossary["groups"]
        caption = (f'{largest.label}，{groups["C"]["name"]} 与 {groups["B"]["name"]} 的成功率之差'
                   f"（95% 区间 {interval(comparison.ci)}）")
        rows = [(largest, comparison)]
    return (f'<figure class="card hero"><figcaption><strong class="hero-value">{value}</strong>'
            f'<span class="hero-caption">{html(caption)}</span></figcaption>'
            f'{table_view(comparison_table(rows, glossary))}</figure>')


def stat(label: str, value: int | None, note: str = "") -> str:
    if value is None:
        note = EMPTY
    note_html = f'<span class="stat-note">{note}</span>' if note else ""
    return (f'<div class="card"><span class="stat-label">{label}</span>'
            f'<strong class="stat">{count(value)}</strong>{note_html}</div>')


def spend_tile(total: float | None, budget: float | None) -> str:
    value = f'{usd(total, 2)} / {usd(budget, 2).rstrip("0").rstrip(".")}'
    visual = empty()
    rows = []
    if total is not None and budget is not None and budget > 0:
        used = total / budget
        state = ("warning", "!", "已超过预算的 90%") if used > 0.9 else ("good", "✓", "预算内")
        visual = (meter(used, value, f"累计花费，占预算 {used:.1%}，{state[2]}",
                        "meter-warning" if used > 0.9 else "")
                  + f'<span class="stat-note">{state_html(state)}</span>')
        rows = [(usd(total, 2), usd(budget, 2), f"{used:.1%}", state_html(state))]
    return (f'<figure class="card"><figcaption><span class="stat-label">已用费用 / 预算</span>'
            f'<strong class="stat">{value}</strong></figcaption>{visual}'
            f'{table_view(table(("累计花费", "预算", "已用比例", "状态"), rows))}</figure>')


def kpis(data: Snapshot) -> str:
    groups = [group for ratio in data.ratios for group in ratio.groups]
    verified = {(ratio.small, ratio.big) for ratio in data.ratios
                if ratio.comparisons[0].verdict == "non-inferior" and ratio.crosses_window
                and all(window_state(group.usage)[0] == "good" for group in ratio.groups if group.group in {"C", "B", "B0"})}
    violations = sum(group.usage.over_window_rows for group in groups)
    state = ("good", "✓", "交给模型的内容都在窗口内")
    if violations:
        state = ("critical", "✗", "有运行超过窗口")
    elif any(group.usage.unknown_rows or group.usage.unmetered_calls for group in groups):
        state = ("warning", "?", "计量不完整")
    regions = next((region.regions for region in data.scale_smoke if region.label == "10M"), None)
    return ('<div class="grid kpis">'
            f'{stat("达到目标的窗口组合", len(verified) if groups else None, "同一对大小窗口只计一次")}'
            f'{stat("超出窗口的运行", violations if groups else None, state_html(state))}'
            f'{spend_tile(data.spend_usd, data.budget_usd)}{stat("ASES 项目自测通过数", data.tests_passing, "这项统计不计入答题成绩")}'
            f'{stat("千万 token 仓库的分区数", regions)}</div>')


def group_label(group: GroupMetrics, glossary: dict) -> str:
    return (name_markup(glossary, "groups", group.group)
            + f'<span class="group-window">{window_phrase(group.window)}</span>')


def success_charts(data: Snapshot, glossary: dict) -> str:
    ticks = tuple((value / 100, f"{value}%") for value in range(0, 101, 25))
    names = glossary["groups"]
    all_bars = [[Bar(names[group.group]["name"], group.outcome.rate, rates(group.outcome),
                     f'{ratio.label}，{names[group.group]["name"]}，{window_phrase(group.window)}。'
                     f'{names[group.group]["one_line"]}。{names[group.group]["explain"]}',
                     group.group == "C", group.group) for group in ratio.groups] for ratio in data.ratios]
    layout = bar_layout([bar for bars in all_bars for bar in bars], ticks)
    panels = []
    for ratio, bars in zip(data.ratios, all_bars):
        c = next((bar for bar in bars if bar.code == "C" and bar.value is not None), None)
        takeaway = f"{c.name} 的成功率为 {c.value_text}" if c else "按有评分的题目计算成功率"
        data_table = table(("做法", "成功率", "有评分的题", "做对的题", "因运行服务故障排除"), (
            (group_label(group, glossary), rates(group.outcome), count(group.outcome.runs),
             count(group.outcome.successes), count(group.infra)) for group in ratio.groups
        ))
        visual = bars_svg(bars, ticks, layout, "各组成功率") if any(bar.value is not None for bar in bars) else empty()
        panels.append(figure(ratio.label, takeaway, visual, data_table))
    return f'<div class="grid multiples">{"".join(panels)}</div>' if panels else empty()


def forest(ratios: Sequence[RatioMetrics], glossary: dict) -> str:
    rows = comparison_rows(ratios)
    visual = empty()
    if any(comp.pairs for _, comp in rows):
        labels = [f"{ratio.label} · {comparison_name(comp, glossary)}" for ratio, comp in rows]
        left = max(label_width(label) for label in labels) + 15
        span, top, step = 490, 26, 27
        width = left + span + max(label_width(label) for _, _, label in VERDICTS.values()) + 62
        bottom = top + len(rows) * step

        def x(value: float) -> float:
            return left + (value + 1) / 2 * span

        shapes = []
        for value in (-100, -50, 0, 50, 100):
            point = x(value / 100)
            shapes.append(line(point, top, point, bottom, "axis-line" if value == 0 else "grid-line"))
            tick = f"{value:+d}".replace("-", "−") if value else "0"
            shapes.append(svg_text(point, bottom + 15, tick, anchor="middle", css="axis-label"))
        shapes.append(line(left, bottom, left + span, bottom, "axis-line"))
        margin = x(-EPSILON)
        shapes.extend((line(margin, top, margin, bottom, "margin-line"),
                       svg_text(margin - 6, 13, "判定线 −3 个百分点", anchor="end", css="axis-label")))
        for i, ((ratio, comp), label) in enumerate(zip(rows, labels)):
            y = top + i * step + step // 2
            tone, icon, verdict = VERDICTS[comp.verdict]
            shapes.extend((svg_text(left - 9, y, label, anchor="end"),
                           svg_text(left + span + 21, y, icon, css=f"state-mark {tone}"),
                           svg_text(left + span + 43, y, verdict)))
            if comp.delta is None or comp.ci is None:
                continue
            px = x(comp.delta)
            shapes.extend((line(x(comp.ci[0]), y, x(comp.ci[1]), y, "ci-line"),
                           f'<circle class="dot" cx="{px:.2f}" cy="{y}" r="5"/>',
                           hit(px - 12, y, 24, f"{pp(comp.delta)} 个百分点，95% 区间 {interval(comp.ci)}",
                               f"{ratio.label}，{comparison_name(comp, glossary)}，一起做过 {comp.pairs} 题，{verdict}")))
        visual = plot(width, bottom + 27, "同一道题的成功率差距与 95% 区间", shapes)
    return figure(f'{glossary["groups"]["C"]["name"]} 与其他做法的成功率差距',
                  "只比较双方都做过的题。圆点是差距（百分点），横线是 95% 区间。", visual,
                  comparison_table(rows, glossary))


def type_charts(ratios: Sequence[RatioMetrics], glossary: dict) -> str:
    panels = []
    for ratio in ratios:
        visible, values = [], []
        for group in ratio.groups if ratio.task_types else ():
            label = group_label(group, glossary)
            graphic_row, data_row = [label], [label]
            for kind in ratio.task_types:
                outcome = group.per_type.get(kind)
                if outcome is None or outcome.rate is None:
                    graphic_row.append("—")
                    data_row.append("—")
                    continue
                hint = f'{ratio.label}，{glossary["groups"][group.group]["name"]}，{glossary["task_types"][kind]["name"]} 成功率'
                graphic = meter(outcome.rate, rates(outcome), hint, "" if group.group == "C" else "meter-muted")
                graphic_row.append(f'<span class="cell-meter">{graphic}<span>{percent(outcome.rate)}</span></span>')
                data_row.append(rates(outcome))
            visible.append(graphic_row)
            values.append(data_row)
        headers = ("做法", *(name_markup(glossary, "task_types", kind) for kind in ratio.task_types))
        panels.append(figure(ratio.label, "按题型统计成功率。", table(headers, visible, markup_headers=True),
                             table(headers, values, markup_headers=True)))
    return f'<div class="grid type-panels">{"".join(panels)}</div>' if panels else empty()


def funnel_bar(funnel: Funnel, round_label: str, name: str) -> str:
    segments = []
    for key, label, css in FUNNEL_STAGES:
        value = funnel.counts[key]
        if value:
            hint = f"{round_label}，{name}，{label}"
            segments.append(f'<span class="funnel-seg {css}" style="flex-grow:{value}" '
                            f'{tooltip_attrs(f"{value} / {funnel.items} 项", hint)}></span>')
    return f'<span class="funnel-bar">{"".join(segments)}</span>'


def funnel_legend() -> str:
    items = "".join(f'<span><i class="funnel-seg {css}" aria-hidden="true"></i>{html(label)}</span>'
                    for _, label, css in FUNNEL_STAGES)
    return f'<p class="funnel-legend">{items}</p>'


def funnel_takeaway(funnels: Sequence[Funnel], glossary: dict) -> str:
    parts = []
    for funnel in funnels:
        name = glossary["groups"][funnel.group]["name"]
        if funnel.counts["final"] == funnel.items:
            parts.append(f"{name} {funnel.items} 项全部写进答案")
            continue
        count, key = max((funnel.counts[key], key) for key, _, _ in FUNNEL_STAGES[1:])
        parts.append(f"{name} 有 {count} 项{FUNNEL_PHRASES[key]}")
    return "；".join(parts) + "。"


def fidelity_charts(ratios: Sequence[RatioMetrics], glossary: dict) -> str:
    panels = []
    for ratio in ratios:
        if not ratio.fidelity:
            continue
        visible, values = [], []
        most = max(funnel.runs for funnel in ratio.fidelity)
        for funnel in ratio.fidelity:
            partial = f"（只统计到 {funnel.runs} 道题）" if funnel.runs < most else ""
            name = glossary["groups"][funnel.group]["name"]
            label = name_markup(glossary, "groups", funnel.group)
            visible.append([label, funnel_bar(funnel, ratio.label, name),
                            f"{funnel.counts['final']} / {funnel.items}{partial}",
                            str(funnel.extras) if funnel.extras else "0"])
            values.append([label, str(funnel.runs), *(str(funnel.counts[key]) for key, _, _ in FUNNEL_STAGES),
                           str(funnel.extras)])
        headers = ("做法", "每个标准答案项停在哪一步", "写进答案", "多报")
        data_headers = ("做法", "有效题数", *(label for _, label, _ in FUNNEL_STAGES), "多报")
        panels.append(figure(ratio.label, funnel_takeaway(ratio.fidelity, glossary),
                             table(headers, visible, markup_headers=True),
                             table(data_headers, values, markup_headers=True)))
    if not panels:
        return empty()
    intro = ('<p class="section-intro">全仓审计题要找出所有违反同一条规则的函数，每个这样的函数就是一个“标准答案项”。'
             '下面把每一项最后停在哪一步画出来：没看到（从没读到它所在的代码）→ 看到没认出 → 交接中丢失 → '
             '最后没写进答案 → 写进答案。“多报”是答案里多写的、其实没问题的函数。'
             '数据由已有实验记录离线分析得到，没有额外花钱；旧记录没有逐步的交接日志，'
             'ASES 两组只能区分“看到”和“写进答案”。</p>')
    return intro + funnel_legend() + f'<div class="grid type-panels">{"".join(panels)}</div>'


def cost_ticks(peak: float) -> tuple[tuple[float, str], ...]:
    half = max(peak / 2, 0.0001)
    unit = 10 ** floor(log10(half))
    step = next(unit * scale for scale in (1, 2, 5, 10) if unit * scale >= half)
    digits = max(2, -floor(log10(step)))
    return tuple((i * step, usd(i * step, digits)) for i in range(3))


def cost_charts(ratios: Sequence[RatioMetrics], glossary: dict) -> str:
    names = glossary["groups"]
    all_bars = [[Bar(names[group.group]["name"], group.median_usd, usd(group.median_usd),
                     f'{ratio.label}，{names[group.group]["name"]} 每题费用中位数。'
                     f'{names[group.group]["one_line"]}。{names[group.group]["explain"]}',
                     group.group == "C", group.group)
                 for group in ratio.groups] for ratio in ratios]
    flat = [bar for bars in all_bars for bar in bars]
    ticks = cost_ticks(max((bar.value or 0 for bar in flat), default=0))
    layout = bar_layout(flat, ticks)
    panels = []
    for ratio, bars in zip(ratios, all_bars):
        multiple = f"{ratio.cost_ratio:.2f} 倍" if ratio.cost_ratio is not None else "—"
        caption = f'{names["C"]["name"]} 的每题费用中位数是 {names["B"]["name"]} 的 {multiple}' if ratio.cost_ratio else ""
        visual = bars_svg(bars, ticks, layout, "各组每题费用中位数") if any(bar.value is not None for bar in bars) else empty()
        data_table = table(("做法", "每题费用中位数", "每题平均费用"), (
            (group_label(group, glossary), usd(group.median_usd), usd(group.mean_usd)) for group in ratio.groups
        ))
        panels.append(figure(ratio.label, caption, visual, data_table))
    return f'<div class="grid multiples">{"".join(panels)}</div>' if panels else empty()


def window_state(usage: report.WindowUsage) -> State:
    if usage.over_window_rows:
        return "critical", "✗", "超窗"
    if usage.unknown_rows or usage.unmetered_calls:
        return "warning", "?", "计量不完整"
    if usage.maximum:
        return "good", "✓", "合规"
    return "warning", "?", "无交付记录"


def window_charts(ratios: Sequence[RatioMetrics], glossary: dict) -> str:
    panels = []
    whole = glossary["groups"]["B0"]["name"]
    for ratio in ratios:
        items, rows = [], []
        for group in ratio.groups:
            usage = group.usage
            state = window_state(usage)
            label = f"{count(usage.maximum)} / {count(group.window)}"
            graphic = (meter(usage.maximum / group.window, label,
                             f'{ratio.label}，{glossary["groups"][group.group]["name"]} 单次最大用量，{state[2]}，'
                             f"未计量 {usage.unmetered_calls} 次",
                             "meter-critical" if usage.over_window_rows else "")
                       if usage.maximum is not None else "")
            items.append(f'<li><div class="row-heading"><strong>{group_label(group, glossary)}</strong>'
                         f'<span class="window-label">{label} {state_html(state)}</span></div>{graphic}</li>')
            rows.append((group_label(group, glossary), count(usage.maximum), count(group.window), count(usage.unmetered_calls),
                         count(usage.unknown_rows), count(group.infra), state_html(state)))
        list_html = f'<ul class="window-list">{"".join(items)}</ul>' if items else empty()
        cross_table = ""
        if ratio.crosses_window is None:
            cross = f'<p class="cross-window">{html(whole)}的实际输入量待记录。</p>'
        else:
            state = (("good", "✓", "只装得进大窗口") if ratio.crosses_window
                     else ("warning", "?", "实际输入量未落在两个窗口上限之间"))
            cross = (f'<p class="cross-window">{html(whole)}实际输入 {count(ratio.b0_prompt_tokens)} token，'
                     f'{state_html(state)}。</p>')
            cross_table = table(("做法", "小窗口上限", "实际输入 token", "大窗口上限", "能否一次读完"), (
                (name_markup(glossary, "groups", "B0"), count(ratio.small), count(ratio.b0_prompt_tokens),
                 count(ratio.big), state_html(state)),
            ))
        data_table = table(("做法", "单次最大用量", "窗口上限", "未计量调用", "缺少用量的运行", "因运行服务故障排除", "状态"), rows)
        panels.append(figure(ratio.label, "每次用量包括输入和输出。", list_html + cross, data_table + cross_table))
    return f'<div class="grid multiples">{"".join(panels)}</div>' if panels else empty()


def experiments(data: Snapshot) -> str:
    rows = [(html(exp.path), count(exp.rows), count(exp.ok), count(exp.failed), count(exp.infra), usd(exp.ledger_usd))
            for exp in data.experiments]
    has_data = any(exp.rows is not None or exp.ledger_usd is not None for exp in data.experiments)
    watcher = EMPTY
    if data.watcher:
        stamp, status = data.watcher.timestamp, data.watcher.status
        for key, label in (("available", ("服务不可用", "服务可用")),
                           ("funded", ("余额不足", "余额充足")), ("peak", ("计费低峰", "计费高峰"))):
            status = status.replace(f"{key}=True", label[1]).replace(f"{key}=False", label[0])
        watcher = f'<time datetime="{html(stamp.replace(" ", "T", 1))}">{html(stamp)}</time>{html(status)}'
    return (f'<div class="card">'
            f'{table(("实验目录", "运行次数", "做对", "做错", "因运行服务故障排除", "记录的总费用"), rows)}'
            f'{empty() if rows and not has_data else ""}'
            f'<p class="watcher"><strong>续跑监控</strong>　{watcher}</p></div>')


def roadmap(data: Snapshot, plain: PlainText) -> str:
    roadmap_items = []
    for item in data.roadmap:
        state = state_html(ROADMAP_STATES.get(item.state, UNKNOWN_STATE))
        cost = f"估算费用 {usd(item.cost_usd, 2)}" if item.cost_usd is not None else ""
        notes = " · ".join(filter(None, (cost, plain(item.note))))
        note = f'<p class="note">{html(notes)}</p>' if notes else ""
        roadmap_items.append(f'<li><div class="row-heading"><span>{html(plain(item.item))}</span>{state}</div>{note}</li>')
    codex = "".join(f'<li class="row-heading"><span>{html(task.id)} · {html(plain(task.title))}</span>'
                    f'{state_html(ROADMAP_STATES.get(task.state, UNKNOWN_STATE))}</li>' for task in data.codex_tasks)
    milestones = f'<ul class="roadmap">{"".join(roadmap_items)}</ul>' if roadmap_items else empty()
    tasks = f'<ul class="codex">{codex}</ul>' if codex else empty()
    estimates = table(("事项", "估算费用"), ((html(plain(item.item)), usd(item.usd, 2)) for item in data.cost_estimates))
    estimate_card = f'<div class="estimates"><h3>费用估算</h3>{estimates}</div>' if data.cost_estimates else ""
    return ('<div class="grid two-columns">'
            f'<div class="card"><h3>里程碑</h3>{milestones}</div>'
            f'<div class="card"><h3>研发任务</h3>{tasks}{estimate_card}</div></div>')


def scale(data: Snapshot) -> str:
    info = table(("仓库大小", "仓库 token 数", "文件数", "区域数", "建立索引用了多少秒", "区域目录 token 数"), (
        (html(item.label), count(item.tokens), count(item.files), count(item.regions), str(item.index_s),
         count(item.region_directory_tokens)) for item in data.scale_smoke
    ))
    bars = [Bar(item.label, item.regions, count(item.regions), f"{item.label} 仓库区域数", True)
            for item in data.scale_smoke if item.label in {"900K", "10M"}]
    peak = max((bar.value or 0 for bar in bars), default=0)
    limit = ceil(peak / 10) * 10 or 10
    ticks = ((0, "0"), (limit / 2, count(limit // 2)), (limit, count(limit)))
    visual = bars_svg(bars, ticks, bar_layout(bars, ticks), "仓库规模与区域数") if bars else empty()
    values = table(("规模", "区域数"), ((html(bar.name), bar.value_text) for bar in bars))
    caption = "，".join(f"{bar.name} 为 {bar.value_text} 个区域" for bar in bars) or EMPTY
    return ('<div class="grid two-columns">'
            f'<div class="card"><h3>不同大小的仓库试跑</h3>{info}</div>'
            f'{figure("区域数", caption, visual, values)}</div>')


def section(title: str, content: str) -> str:
    return f'<section class="section"><h2>{title}</h2>{content}</section>'


def footer(reports: Sequence[str]) -> str:
    links = ['<a href="../05-实验结果与结论.md">实验结果与结论</a>',
             '<a href="../06-正式验收方案.md">正式验收方案</a>']
    links.extend(f'<a href="../results/{quote(name)}">{html(Path(name).stem)}</a>' for name in reports)
    return f'<footer>{"".join(links)}</footer>'


def dashboard(data: Snapshot, glossary: dict, plain: PlainText) -> str:
    return f'''
<div class="chapter-title dashboard-title">
<p class="goal">这里汇总各轮实验，不含单独的仓库任务。成功率差按同一道题计算，正数表示 ASES 答对的比例更高。</p>
<details><summary>实验目标</summary><p>{html(plain(data.goal) or EMPTY)}</p></details>
</div>
{hero(data.ratios, glossary)}
{kpis(data)}
{section("成功率", success_charts(data, glossary))}
{section("同题比较", forest(data.ratios, glossary))}
{section("按题型", type_charts(data.ratios, glossary))}
{section("信息在哪里丢失（全仓审计题）", fidelity_charts(data.ratios, glossary))}
{section("每题费用", cost_charts(data.ratios, glossary))}
{section("每次调用是否都在窗口内", window_charts(data.ratios, glossary))}
{section("实验状态", experiments(data))}
{section("路线图", roadmap(data, plain))}
{section("规模", scale(data))}
{footer(data.reports)}
'''


def snapshot_json(data: Snapshot, content: dict, displayed: dict, glossary: dict, plain: PlainText) -> str:
    # Do not copy the raw comparison models through asdict before choosing an export density.
    payload = {field.name: getattr(data, field.name) for field in fields(data)
               if field.name not in {"task_comparisons", "launched_jobs"}}
    payload["content"] = content
    payload["glossary"] = glossary
    payload["display_content"] = {key: displayed[key] for key in ("layers", "modules", "techniques", "flows", "questions")}

    def pack(limits: task_compare.ExportLimits, task_limit: int | None = None, job_limit: int | None = None) -> str:
        payload["task_comparisons"] = task_compare.export_views(data.task_comparisons, limits, glossary, task_limit)
        payload["launched_jobs"] = portal_jobs.export_jobs(data.launched_jobs, limits, glossary, job_limit)
        payload["comparison_export"] = limits != task_compare.EXPORT_LIMITS[0] or task_limit is not None or job_limit is not None
        raw = json.dumps(payload, default=asdict, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
        return plain.encode_source(raw).replace("<", r"\u003c")

    for limits in task_compare.EXPORT_LIMITS:
        packed = pack(limits)
        if len(packed.encode("utf-8")) <= SNAPSHOT_LIMIT:
            return packed
    task_limit = max((len(item.tasks) for item in data.task_comparisons), default=0)
    while task_limit:
        task_limit //= 2
        packed = pack(task_compare.EXPORT_LIMITS[-1], task_limit)
        if len(packed.encode("utf-8")) <= SNAPSHOT_LIMIT:
            return packed
    for job_limit in range(len(data.launched_jobs) - 1, -1, -1):
        packed = pack(task_compare.EXPORT_LIMITS[-1], 0, job_limit)
        if len(packed.encode("utf-8")) <= SNAPSHOT_LIMIT:
            return packed
    raise ValueError("The base portal snapshot exceeds the 1.5 MB limit")


def render(data: Snapshot, content: dict, glossary: dict) -> str:
    plain = PlainText(glossary)
    displayed = display_content(content, plain)
    payload = snapshot_json(data, content, displayed, glossary, plain)
    chapters = (
        views.launch(glossary), views.reports(data.generated_at, dashboard(data, glossary, plain)),
        views.architecture(displayed, glossary), views.techniques(displayed, data.showcase["copy"]),
        views.design_html(displayed["design"]),
    )
    panels = "\n".join(views.panel(key, chapter) for (key, _), chapter in zip(views.TABS, chapters, strict=True))
    style = "\n".join((ASSETS / name).read_text(encoding="utf-8") for name in
                      ("portal.css", "eval.css", "task_navigation.css", "experiment.css", "experiment_report.css"))
    script = "\n".join((ASSETS / name).read_text(encoding="utf-8")
                       for name in ("portal.js", "architecture.js", "overview.js", "replay.js", "comparison.js",
                                    "batch.js", "eval.js", "eval_arms.js", "eval_job.js", "eval_detail.js",
                                    "experiment.js", "experiment_report.js", "launch.js", "showcase.js"))
    return f'''<!doctype html>
<html lang="zh-CN" data-theme="auto" data-portal-mode="static">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ASES 技术门户</title>
<style>{STYLES}{style}</style>
</head>
<body>
<div class="site-head"><div class="site-inner">
  <header class="masthead"><div><span class="brand-mark">{views.icon("brand")}</span><h1>ASES 技术门户</h1></div>
  <button type="button" id="glossary-open" aria-controls="glossary-section" aria-haspopup="dialog">查术语</button>
  <button type="button" id="theme-toggle">切换主题</button></header>
  {views.navigation()}
</div></div>
<div class="page">
<main>
{panels}
</main>
</div>
<div class="tooltip" id="tooltip" role="tooltip" hidden><strong></strong><span></span></div>
{views.glossary_html(glossary)}
{views.DIALOG}
<script type="application/json" id="data">{payload}</script>
<script>{SCRIPT}</script>
<script>(() => {{
{script}
mountPortal();
}})();</script>
</body>
</html>
'''


def write_text(out: Path, document: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, document)


def build_portal(root: Path, out: Path, now: datetime, design_out: Path | None = None) -> Path:
    content = read_json(SOURCE_ROOT / PORTAL / "content.json")
    glossary = read_json(SOURCE_ROOT / PORTAL / "glossary.json")
    document = render(collect(root.resolve(), now, glossary), content, glossary)
    write_text(out, document)
    if design_out is not None:
        write_text(design_out, views.design_markdown(content["design"], content))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=Path("."), type=Path, help="repository to read experiment data from")
    parser.add_argument("--out", type=Path, help="output path relative to cwd (default: ROOT/docs/portal/index.html)")
    parser.add_argument("--design-out", type=Path, help="also generate the design chapter at this Markdown path")
    parser.add_argument("--now", type=datetime.fromisoformat, help="generation time in ISO 8601")
    args = parser.parse_args()
    now = args.now if args.now is not None else datetime.now().astimezone().replace(microsecond=0)
    out = args.out or args.root / DEFAULT_OUT
    print(build_portal(args.root, out.resolve(), now, args.design_out))


if __name__ == "__main__":
    main()
