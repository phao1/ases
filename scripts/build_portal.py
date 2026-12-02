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
from tempfile import NamedTemporaryFile
from unicodedata import east_asian_width
from urllib.parse import quote

# The interpreter can belong to another worktree's editable installation.
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "src"))

from ases.bench import report
from ases.bench.schema import QA_TYPES, RunResult, Task, read_results, read_tasks
from ases.ledger import Ledger

import portal_comparison as task_compare
import portal_jobs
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
    window: int
    usage: report.WindowUsage
    infra: int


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
    group_descriptions: dict[str, str]
    experiments: tuple[Experiment, ...]
    watcher: Watcher | None
    roadmap: tuple[RoadmapItem, ...]
    codex_tasks: tuple[CodexTask, ...]
    scale_smoke: tuple[ScaleSmoke, ...]
    cost_estimates: tuple[Estimate, ...]
    reports: tuple[str, ...]
    task_comparisons: tuple[task_compare.TaskSet, ...]
    launched_jobs: tuple[portal_jobs.LaunchedJob, ...]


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


def load_rows(path: Path) -> list[RunResult] | None:
    try:
        return list(report.latest_results(read_results(path / "results.jsonl")).values())
    except FileNotFoundError:
        return None


def load_tasks(exp: Path, root: Path) -> list[Task]:
    location = read_json(exp / "exp.json").get("tasks")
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
                            cwd=root, capture_output=True, text=True, check=True)
    lines = result.stdout.splitlines()
    return float(lines[-1]) if len(lines) > 2 else None  # A ledger line precedes the two summaries.


def outcome(rows: Sequence[RunResult]) -> Outcome:
    successes = sum(row.success for row in rows)
    return Outcome(len(rows), successes, successes / len(rows) if rows else None)


def compare(tasks: Sequence[Task], rows: Sequence[RunResult]) -> tuple[Comparison, ...]:
    scores: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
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


def group_metrics(group: str, rows: list[RunResult], task_types: dict[str, str], window: int,
                  infra: int, root: Path) -> GroupMetrics:
    by_task: dict[str, list[float]] = defaultdict(list)
    by_type: dict[str, list[RunResult]] = defaultdict(list)
    for row in rows:
        by_task[row.task_id].append(row.cost_usd)
        if row.task_id in task_types:
            by_type[task_types[row.task_id]].append(row)
    costs = [fmean(reps) for reps in by_task.values()]
    return GroupMetrics(public_text(group, root), outcome(rows),
                        {kind: outcome(reps) for kind, reps in by_type.items()},
                        median(costs) if costs else None, fmean(costs) if costs else None,
                        window, report.window_usage(rows, window), infra)


def ratio_metrics(spec: dict, exp: Path, rows: list[RunResult], root: Path) -> RatioMetrics:
    tasks = load_tasks(exp, root)
    task_types = {task.id: public_text(task.type, root) for task in tasks}
    valid, infra = report.split_infra(rows)
    grouped: dict[str, list[RunResult]] = defaultdict(list)
    infra_counts: dict[str, int] = defaultdict(int)
    for row in valid:
        grouped[row.group].append(row)
    for row in infra:
        infra_counts[row.group] += 1
    small, big = spec["small"], spec["big"]
    groups = [group_metrics(group, grouped[group], task_types, report.group_window(group, small, big),
                            infra_counts[group], root) for group in sorted(grouped.keys() | infra_counts.keys())]
    groups.sort(key=lambda group: (group.group != "C", group.outcome.rate is None,
                                   -(group.outcome.rate or 0), group.group))
    medians = {group.group: group.median_usd for group in groups}
    c, b = medians.get("C"), medians.get("B")
    prompt_range, _ = report.cross_window(valid, small, big)
    actual = prompt_range[1] if prompt_range else None
    return RatioMetrics(public_text(spec["id"], root), public_text(spec["label"], root),
                        public_path(exp, root), small, big, spec.get("repo_tokens"),
                        tuple(sorted(set(task_types.values()))), tuple(groups), compare(tasks, valid),
                        actual, small < actual <= big if actual is not None else None,
                        c / b if c is not None and b else None)


def experiment_metrics(exp: Path, rows: list[RunResult] | None, root: Path) -> Experiment:
    ledger = exp / "ledger.jsonl"
    cost = Ledger(ledger).total_cost() if ledger.is_file() else None
    path = public_path(exp, root)
    if rows is None:
        return Experiment(path, None, None, None, None, cost)
    valid, infra = report.split_infra(rows)
    ok = sum(row.success for row in valid)
    return Experiment(path, len(rows), ok, len(valid) - ok, len(infra), cost)


def collect(root: Path, now: datetime) -> Snapshot:
    status = read_json(root / PORTAL / "status.json")
    local_status = read_json(SOURCE_ROOT / PORTAL / "status.json")
    ratio_specs = [spec for spec in status.get("ratios", [])
                   if task_compare.artifact(root / spec["exp"], root) is not None]
    experiment_paths = [path for loc in status.get("experiments", [])
                        if (path := task_compare.artifact(root / loc, root)) is not None]
    ratio_paths = [(root / spec["exp"]).resolve() for spec in ratio_specs]
    comparison_specs = ratio_specs + status.get("task_comparisons", local_status.get("task_comparisons", []))
    comparison_paths = [path for spec in comparison_specs
                        if (path := task_compare.artifact(root / spec["exp"], root)) is not None]
    results = {exp: load_rows(exp) for exp in set(experiment_paths + ratio_paths + comparison_paths)}
    formal = read_json(SOURCE_ROOT / "bench/protocols/ecc-v1.json")

    def clean(value: str) -> str:
        return public_text(value, root)

    return Snapshot(
        generated_at=now.isoformat(), goal=clean(status.get("goal", "")),
        budget_usd=status.get("budget_usd"), tests_passing=status.get("tests_passing"),
        spend_usd=total_spend(root),
        ratios=tuple(ratio_metrics(spec, exp, results[exp] or [], root)
                     for spec, exp in zip(ratio_specs, ratio_paths)),
        group_descriptions={clean(group): clean(text) for group, text in status.get("groups", {}).items()},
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
        task_comparisons=task_compare.ratio_views(comparison_specs, results, root, load_tasks, clean,
                                                 set(formal["seeds"])),
        launched_jobs=portal_jobs.launched_jobs(root, clean),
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

  const tip = document.getElementById('tooltip');
  const value = tip.querySelector('strong');
  const name = tip.querySelector('span');
  let active = null;
  function position(x, y) {
    const left = Math.max(8, Math.min(x + 12, innerWidth - tip.offsetWidth - 8));
    const bottom = y + 12 + tip.offsetHeight;
    const top = Math.max(8, bottom <= innerHeight - 8 ? y + 12 : y - tip.offsetHeight - 12);
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }
  function show(mark, x, y) {
    active = mark;
    value.textContent = mark.dataset.value;
    name.textContent = mark.dataset.label;
    tip.hidden = false;
    position(x, y);
  }
  function showFocus(mark) {
    const bounds = mark.getBoundingClientRect();
    show(mark, bounds.left + bounds.width / 2, bounds.bottom);
  }
  function hide() {
    active = null;
    tip.hidden = true;
  }
  for (const mark of document.querySelectorAll('[data-value]')) {
    mark.addEventListener('pointerenter', event => show(mark, event.clientX, event.clientY));
    mark.addEventListener('pointermove', event => {
      if (active === mark) position(event.clientX, event.clientY);
    });
    mark.addEventListener('pointerleave', () => {
      if (active !== mark) return;
      if (document.activeElement === mark) showFocus(mark);
      else hide();
    });
    mark.addEventListener('focus', () => showFocus(mark));
    mark.addEventListener('blur', () => { if (active === mark) hide(); });
  }
  document.addEventListener('keydown', event => { if (event.key === 'Escape') hide(); });
  window.addEventListener('resize', hide);
})();
"""


State = tuple[str, str, str]
VERDICTS: dict[str, State] = {
    "non-inferior": ("good", "✓", "非劣"),
    "inferior": ("critical", "✗", "劣于"),
    "inconclusive": ("warning", "?", "不确定"),
    "insufficient pairs": ("warning", "?", "试跑"),
    "uninformative": ("warning", "?", "无信息"),
    "no pairs": ("warning", "?", "无信息"),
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


def table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    """Headers are text. The caller supplies escaped text or markup for each cell."""
    head = "".join(f'<th scope="col">{html(value)}</th>' for value in headers)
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


@dataclass(frozen=True)
class BarLayout:
    left: int
    span: int
    width: int


def bar_layout(bars: Sequence[Bar], ticks: Sequence[tuple[float, str]]) -> BarLayout:
    tick_width = max(label_width(label) for _, label in ticks)
    left = max(max((label_width(bar.name) + 14 for bar in bars), default=0), tick_width // 2 + 4)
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
        shapes.append(svg_text(left - 9, y, bar.name, anchor="end"))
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


def comparison_name(comparison: Comparison) -> str:
    return f"C 对 {comparison.second}"


def comparison_rows(ratios: Sequence[RatioMetrics]) -> list[tuple[RatioMetrics, Comparison]]:
    # A comparison with no paired tasks (e.g. a group not run on that set) is omitted, not shown as 无信息.
    return [(ratio, comparison) for ratio in ratios for comparison in ratio.comparisons if comparison.pairs]


def comparison_table(rows: Sequence[tuple[RatioMetrics, Comparison]]) -> str:
    return table(("比例", "比较", "配对题数", "成功率（C / 对照）", "双对", "双错", "仅 C 对", "仅对照对",
                  "差值（pp）", "95% 置信区间（pp）", "符号检验 p 值", "判定"), (
        (html(ratio.label), comparison_name(comp), count(comp.pairs),
         f"{percent(comp.rate_c)} / {percent(comp.rate_second)}",
         count(comp.both), count(comp.neither), count(comp.first_only), count(comp.second_only),
         pp(comp.delta) if comp.delta is not None else "—", interval(comp.ci),
         f"{comp.sign_p:.2f}" if comp.sign_p is not None else "—", state_html(VERDICTS[comp.verdict]))
        for ratio, comp in rows
    ))


def window_name(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:g}M"
    return f"{tokens / 1_000:g}K" if tokens >= 1_000 else str(tokens)


def hero(ratios: Sequence[RatioMetrics]) -> str:
    largest = max(ratios, key=lambda ratio: (ratio.big / ratio.small, ratio.big, ratio.comparisons[0].pairs > 0),
                  default=None)
    value, caption, rows = "—", EMPTY, []
    if largest and (comparison := largest.comparisons[0]).delta is not None:
        value = f"{pp(comparison.delta)}pp"
        caption = (f"{largest.label}：ASES 相对 Pi@{window_name(largest.big)} 的成功率差"
                   f"（95% CI {interval(comparison.ci)}）")
        rows = [(largest, comparison)]
    return (f'<figure class="card hero"><figcaption><strong class="hero-value">{value}</strong>'
            f'<span class="hero-caption">{html(caption)}</span></figcaption>'
            f'{table_view(comparison_table(rows))}</figure>')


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
    return (f'<figure class="card"><figcaption><span class="stat-label">累计花费</span>'
            f'<strong class="stat">{value}</strong></figcaption>{visual}'
            f'{table_view(table(("累计花费", "预算", "已用比例", "状态"), rows))}</figure>')


def kpis(data: Snapshot) -> str:
    groups = [group for ratio in data.ratios for group in ratio.groups]
    verified = {(ratio.small, ratio.big) for ratio in data.ratios
                if ratio.comparisons[0].verdict == "non-inferior" and ratio.crosses_window
                and all(window_state(group.usage)[0] == "good" for group in ratio.groups if group.group in {"C", "B", "B0"})}
    violations = sum(group.usage.over_window_rows for group in groups)
    state = ("good", "✓", "无窗口违规")
    if violations:
        state = ("critical", "✗", "有窗口违规")
    elif any(group.usage.unknown_rows or group.usage.unmetered_calls for group in groups):
        state = ("warning", "?", "计量不完整")
    regions = next((region.regions for region in data.scale_smoke if region.label == "10M"), None)
    return ('<div class="grid kpis">'
            f'{stat("已验证比例", len(verified) if groups else None)}'
            f'{stat("窗口违规", violations if groups else None, state_html(state))}'
            f'{spend_tile(data.spend_usd, data.budget_usd)}{stat("测试通过", data.tests_passing)}'
            f'{stat("10M 区域数", regions)}</div>')


def ratio_title(ratio: RatioMetrics) -> str:
    return f"{ratio.id} · {ratio.label}"


def success_charts(data: Snapshot) -> str:
    ticks = tuple((value / 100, f"{value}%") for value in range(0, 101, 25))
    all_bars = [[Bar(group.group, group.outcome.rate, rates(group.outcome),
                     f"{ratio_title(ratio)}，{data.group_descriptions.get(group.group, group.group)}，{group.group} 成功率",
                     group.group == "C") for group in ratio.groups] for ratio in data.ratios]
    layout = bar_layout([bar for bars in all_bars for bar in bars], ticks)
    panels = []
    for ratio, bars in zip(data.ratios, all_bars):
        c = next((bar for bar in bars if bar.name == "C" and bar.value is not None), None)
        takeaway = f"C 的成功率为 {c.value_text}" if c else "按有效运行计算成功率"
        data_table = table(("组别", "成功率", "有效运行", "成功", "基础设施排除"), (
            (html(group.group), rates(group.outcome), count(group.outcome.runs),
             count(group.outcome.successes), count(group.infra)) for group in ratio.groups
        ))
        visual = bars_svg(bars, ticks, layout, "各组成功率") if any(bar.value is not None for bar in bars) else empty()
        panels.append(figure(ratio_title(ratio), takeaway, visual, data_table))
    return f'<div class="grid multiples">{"".join(panels)}</div>' if panels else empty()


def forest(ratios: Sequence[RatioMetrics]) -> str:
    rows = comparison_rows(ratios)
    visual = empty()
    if any(comp.pairs for _, comp in rows):
        labels = [f"{ratio.id} · {comparison_name(comp)}" for ratio, comp in rows]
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
            tick = f"{value:+d}pp".replace("-", "−") if value else "0pp"
            shapes.append(svg_text(point, bottom + 15, tick, anchor="middle", css="axis-label"))
        shapes.append(line(left, bottom, left + span, bottom, "axis-line"))
        margin = x(-EPSILON)
        shapes.extend((line(margin, top, margin, bottom, "margin-line"),
                       svg_text(margin - 6, 13, "非劣界 −3pp", anchor="end", css="axis-label")))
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
                           hit(px - 12, y, 24, f"{pp(comp.delta)}pp，95% CI {interval(comp.ci)}",
                               f"{ratio_title(ratio)}，{comparison_name(comp)}，配对 {comp.pairs} 题，{verdict}")))
        visual = plot(width, bottom + 27, "各比例的配对成功率差与 95% 置信区间", shapes)
    return figure("C 与对照组的成功率差", "每题先对重复运行取均值，横线为 95% 置信区间。", visual,
                  comparison_table(rows))


def type_charts(ratios: Sequence[RatioMetrics]) -> str:
    panels = []
    for ratio in ratios:
        visible, values = [], []
        for group in ratio.groups if ratio.task_types else ():
            label = html(group.group)
            graphic_row, data_row = [label], [label]
            for kind in ratio.task_types:
                outcome = group.per_type.get(kind)
                if outcome is None or outcome.rate is None:
                    graphic_row.append("—")
                    data_row.append("—")
                    continue
                hint = f"{ratio_title(ratio)}，{group.group}，{kind} 成功率"
                graphic = meter(outcome.rate, rates(outcome), hint, "" if group.group == "C" else "meter-muted")
                graphic_row.append(f'<span class="cell-meter">{graphic}<span>{percent(outcome.rate)}</span></span>')
                data_row.append(rates(outcome))
            visible.append(graphic_row)
            values.append(data_row)
        headers = ("组别", *ratio.task_types)
        panels.append(figure(ratio_title(ratio), "按题型统计成功率。", table(headers, visible), table(headers, values)))
    return f'<div class="grid type-panels">{"".join(panels)}</div>' if panels else empty()


def cost_ticks(peak: float) -> tuple[tuple[float, str], ...]:
    half = max(peak / 2, 0.0001)
    unit = 10 ** floor(log10(half))
    step = next(unit * scale for scale in (1, 2, 5, 10) if unit * scale >= half)
    digits = max(2, -floor(log10(step)))
    return tuple((i * step, usd(i * step, digits)) for i in range(3))


def cost_charts(ratios: Sequence[RatioMetrics]) -> str:
    all_bars = [[Bar(group.group, group.median_usd, usd(group.median_usd),
                     f"{ratio_title(ratio)}，{group.group} 每题费用中位数", group.group == "C")
                 for group in ratio.groups] for ratio in ratios]
    flat = [bar for bars in all_bars for bar in bars]
    ticks = cost_ticks(max((bar.value or 0 for bar in flat), default=0))
    layout = bar_layout(flat, ticks)
    panels = []
    for ratio, bars in zip(ratios, all_bars):
        multiple = f"{ratio.cost_ratio:.2f} 倍" if ratio.cost_ratio is not None else "—"
        caption = f"C / B 费用中位数比：{multiple}"
        visual = bars_svg(bars, ticks, layout, "各组每题费用中位数") if any(bar.value is not None for bar in bars) else empty()
        data_table = table(("组别", "费用中位数", "平均费用"), (
            (html(group.group), usd(group.median_usd), usd(group.mean_usd)) for group in ratio.groups
        ))
        panels.append(figure(ratio_title(ratio), caption, visual, data_table))
    return f'<div class="grid multiples">{"".join(panels)}</div>' if panels else empty()


def window_state(usage: report.WindowUsage) -> State:
    if usage.over_window_rows:
        return "critical", "✗", "超窗"
    if usage.unknown_rows or usage.unmetered_calls:
        return "warning", "?", "计量不完整"
    if usage.maximum:
        return "good", "✓", "合规"
    return "warning", "?", "无交付记录"


def window_charts(ratios: Sequence[RatioMetrics]) -> str:
    panels = []
    for ratio in ratios:
        items, rows = [], []
        for group in ratio.groups:
            usage = group.usage
            state = window_state(usage)
            label = f"{count(usage.maximum)} / {count(group.window)}"
            graphic = (meter(usage.maximum / group.window, label,
                             f"{ratio_title(ratio)}，{group.group} 最大交付令牌数 / 窗口，{state[2]}，"
                             f"未计量 {usage.unmetered_calls} 次",
                             "meter-critical" if usage.over_window_rows else "")
                       if usage.maximum is not None else "")
            items.append(f'<li><div class="row-heading"><strong>{html(group.group)}</strong>'
                         f'<span class="window-label">{label} {state_html(state)}</span></div>{graphic}</li>')
            rows.append((html(group.group), count(usage.maximum), count(group.window), count(usage.unmetered_calls),
                         count(usage.unknown_rows), count(group.infra), state_html(state)))
        list_html = f'<ul class="window-list">{"".join(items)}</ul>' if items else empty()
        cross_table = ""
        if ratio.crosses_window is None:
            cross = f'<p class="cross-window">B0 实际输入：{EMPTY}</p>'
        else:
            state = ("good", "✓", "满足") if ratio.crosses_window else ("critical", "✗", "不满足")
            cross = (f'<p class="cross-window">{count(ratio.small)} &lt; B0 实际输入 ≤ {count(ratio.big)}：'
                     f'{state_html(state)}（{count(ratio.b0_prompt_tokens)} 令牌）</p>')
            cross_table = table(("跨窗检查", "小窗", "最大输入令牌数", "大窗", "条件"), (
                ("B0 实际输入", count(ratio.small), count(ratio.b0_prompt_tokens), count(ratio.big), state_html(state)),
            ))
        data_table = table(("组别", "最大交付令牌数", "窗口", "未计量调用", "缺少计量的运行", "基础设施排除", "状态"), rows)
        panels.append(figure(ratio_title(ratio), "交付令牌数包含提示和回复。", list_html + cross, data_table + cross_table))
    return f'<div class="grid multiples">{"".join(panels)}</div>' if panels else empty()


def experiments(data: Snapshot) -> str:
    rows = [(html(exp.path), count(exp.rows), count(exp.ok), count(exp.failed), count(exp.infra), usd(exp.ledger_usd))
            for exp in data.experiments]
    has_data = any(exp.rows is not None or exp.ledger_usd is not None for exp in data.experiments)
    watcher = EMPTY
    if data.watcher:
        stamp, status = data.watcher.timestamp, data.watcher.status
        watcher = f'<time datetime="{html(stamp.replace(" ", "T", 1))}">{html(stamp)}</time>{html(status)}'
    return (f'<div class="card">'
            f'{table(("实验目录", "记录数", "通过", "失败", "基础设施排除", "账本费用"), rows)}'
            f'{empty() if rows and not has_data else ""}'
            f'<p class="watcher"><strong>续跑监控</strong>　{watcher}</p></div>')


def roadmap(data: Snapshot) -> str:
    roadmap_items = []
    for item in data.roadmap:
        state = state_html(ROADMAP_STATES.get(item.state, UNKNOWN_STATE))
        cost = f"估算费用 {usd(item.cost_usd, 2)}" if item.cost_usd is not None else ""
        notes = " · ".join(filter(None, (cost, item.note)))
        note = f'<p class="note">{html(notes)}</p>' if notes else ""
        roadmap_items.append(f'<li><div class="row-heading"><span>{html(item.item)}</span>{state}</div>{note}</li>')
    codex = "".join(f'<li class="row-heading"><span>{html(task.id)} · {html(task.title)}</span>'
                    f'{state_html(ROADMAP_STATES.get(task.state, UNKNOWN_STATE))}</li>' for task in data.codex_tasks)
    milestones = f'<ul class="roadmap">{"".join(roadmap_items)}</ul>' if roadmap_items else empty()
    tasks = f'<ul class="codex">{codex}</ul>' if codex else empty()
    estimates = table(("事项", "估算费用"), ((html(item.item), usd(item.usd, 2)) for item in data.cost_estimates))
    estimate_card = f'<div class="estimates"><h3>费用估算</h3>{estimates}</div>' if data.cost_estimates else ""
    return ('<div class="grid two-columns">'
            f'<div class="card"><h3>里程碑</h3>{milestones}</div>'
            f'<div class="card"><h3>Codex 任务</h3>{tasks}{estimate_card}</div></div>')


def scale(data: Snapshot) -> str:
    info = table(("规模", "令牌数", "文件数", "区域数", "索引耗时（秒）", "区域目录令牌数"), (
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
            f'<div class="card"><h3>规模冒烟测试</h3>{info}</div>'
            f'{figure("区域数", caption, visual, values)}</div>')


def section(title: str, content: str) -> str:
    return f'<section class="section"><h2>{title}</h2>{content}</section>'


def footer(reports: Sequence[str]) -> str:
    links = ['<a href="../05-实验结果与结论.md">实验结果与结论</a>',
             '<a href="../06-正式验收方案.md">正式验收方案</a>']
    links.extend(f'<a href="../results/{quote(name)}">{html(Path(name).stem)}</a>' for name in reports)
    return f'<footer>{"".join(links)}</footer>'


def dashboard(data: Snapshot) -> str:
    generated = html(data.generated_at.replace("T", " ", 1))
    return f'''
<div class="chapter-title dashboard-title">
<h2>实验数据</h2><p class="goal">{html(data.goal or EMPTY)}</p>
<span class="generated">生成于 <time datetime="{html(data.generated_at)}">{generated}</time></span>
</div>
{hero(data.ratios)}
{kpis(data)}
{section("成功率", success_charts(data))}
{section("配对差（森林图）", forest(data.ratios))}
{section("按题型", type_charts(data.ratios))}
{section("每题费用", cost_charts(data.ratios))}
{section("窗口合规", window_charts(data.ratios))}
{section("实验状态", experiments(data))}
{section("路线图", roadmap(data))}
{section("规模", scale(data))}
{footer(data.reports)}
'''


def snapshot_json(data: Snapshot, content: dict) -> str:
    # Do not copy the raw comparison models through asdict before choosing an export density.
    payload = {field.name: getattr(data, field.name) for field in fields(data)
               if field.name not in {"task_comparisons", "launched_jobs"}}
    payload["content"] = content

    def pack(limits: task_compare.ExportLimits, task_limit: int | None = None, job_limit: int | None = None) -> str:
        payload["task_comparisons"] = task_compare.export_views(data.task_comparisons, limits, task_limit)
        payload["launched_jobs"] = portal_jobs.export_jobs(data.launched_jobs, limits, job_limit)
        payload["comparison_export"] = limits != task_compare.EXPORT_LIMITS[0] or task_limit is not None or job_limit is not None
        raw = json.dumps(payload, default=asdict, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
        return raw.replace("<", r"\u003c")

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


def render(data: Snapshot, content: dict) -> str:
    payload = snapshot_json(data, content)
    chapters = (
        views.architecture(content), views.techniques(content), views.COMPARISON,
        views.design_html(content["design"]), dashboard(data), views.LAUNCH,
    )
    panels = "\n".join(views.panel(key, chapter) for (key, _), chapter in zip(views.TABS, chapters, strict=True))
    style = (ASSETS / "portal.css").read_text(encoding="utf-8")
    script = "\n".join((ASSETS / name).read_text(encoding="utf-8")
                       for name in ("portal.js", "architecture.js", "comparison.js", "launch.js"))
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
  <button type="button" id="theme-toggle">切换主题</button></header>
  {views.navigation()}
</div></div>
<div class="page">
<main>
{panels}
</main>
</div>
<div class="tooltip" id="tooltip" aria-hidden="true" hidden><strong></strong><span></span></div>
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
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=out.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(document)
            file.close()
            temp.replace(out)
        finally:
            temp.unlink(missing_ok=True)


def build_portal(root: Path, out: Path, now: datetime, design_out: Path | None = None) -> Path:
    content = read_json(SOURCE_ROOT / PORTAL / "content.json")
    document = render(collect(root.resolve(), now), content)
    write_text(out, document)
    if design_out is not None:
        write_text(design_out, views.design_markdown(content["design"]))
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
