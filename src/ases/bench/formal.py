"""Audit and compare the runs for a pre-registered, multi-seed ECC protocol."""

from __future__ import annotations

import subprocess
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
from math import fsum
from pathlib import Path
from statistics import fmean, median

from ases import config
from ases.ledger import Ledger

from .protocol import Comparison, Protocol, exp_dir
from .report import (
    _sign_test, bootstrap_interval, comparison_verdict, cross_window, group_window,
    latest_results, split_infra, window_usage,
)
from .runners import _run_id
from .schema import RunResult, Task, TaskType, read_results, read_tasks


@dataclass
class _SeedRuns:
    seed: int
    tasks: list[Task]
    valid: list[RunResult]
    infra: list[RunResult]
    expected: int
    missing: list[str]
    task_hash_matches: bool | None
    ledger_cost: float


def _read_seed(protocol: Protocol, root: Path, seed: int) -> _SeedRuns:
    directory = exp_dir(root, seed)
    task_path = directory / "tasks.jsonl"
    tasks = sorted((t for t in read_tasks(task_path) if t.type in protocol.task_types), key=lambda t: t.id)
    task_ids = {task.id for task in tasks}
    result_path = directory / "results.jsonl"
    latest = latest_results(read_results(result_path) if result_path.exists() else [])
    rows = [row for row in latest.values() if row.task_id in task_ids]
    valid, infra = split_infra(rows)
    expected = {(_run_id(group, task, rep), task.id, group)
                for task, group, rep in product(tasks, protocol.groups, range(protocol.reps))}
    missing = sorted(expected - {(row.run_id, row.task_id, row.group) for row in rows})
    pinned = protocol.task_sha256.get(str(seed))
    return _SeedRuns(
        seed, tasks, valid, infra, len(expected), [run_id for run_id, _, _ in missing],
        None if pinned is None else sha256(task_path.read_bytes()).hexdigest() == pinned,
        Ledger(directory / "ledger.jsonl").total_cost(),
    )


@dataclass(frozen=True)
class _Unit:
    seed: int
    kind: TaskType
    scores: dict[str, float]
    costs: dict[str, float]


def _units(seeds: list[_SeedRuns]) -> list[_Unit]:
    units = []
    for seed in seeds:
        rows: dict[str, dict[str, list[RunResult]]] = defaultdict(lambda: defaultdict(list))
        for row in seed.valid:
            rows[row.task_id][row.group].append(row)
        for task in seed.tasks:
            groups = rows[task.id]
            units.append(_Unit(
                seed.seed, task.type,
                {group: fmean(row.success for row in reps) for group, reps in groups.items()},
                {group: fsum(row.cost_usd for row in reps) for group, reps in groups.items()},
            ))
    return units


@dataclass(frozen=True)
class _PairedEstimate:
    pairs: int
    rates: tuple[float, float]
    delta: float
    interval: tuple[float, float]
    discordant: tuple[int, int]
    concordant: tuple[int, int]


def _compare(protocol: Protocol, comparison: Comparison, units: list[_Unit]) -> _PairedEstimate | None:
    first, second = comparison
    strata: dict[tuple[int, TaskType], list[float]] = defaultdict(list)
    left, right = [], []
    # Units arrive in (seed, task ID) order, also for subsets used in the breakdowns.
    for unit in units:
        if first in unit.scores and second in unit.scores:
            a, b = unit.scores[first], unit.scores[second]
            left.append(a)
            right.append(b)
            strata[unit.seed, unit.kind].append(a - b)
    if not left:
        return None
    ordered = [strata[key] for key in sorted(strata)]
    tail = (1 - protocol.confidence) / 2
    interval = bootstrap_interval(ordered, protocol.bootstrap_seed, protocol.n_boot,
                                  percentiles=(tail, 1 - tail))
    return _PairedEstimate(
        len(left), (fmean(left), fmean(right)), fmean(a - b for a, b in zip(left, right)), interval,
        (sum(a >= 0.5 > b for a, b in zip(left, right)), sum(b >= 0.5 > a for a, b in zip(left, right))),
        (sum(a >= 0.5 and b >= 0.5 for a, b in zip(left, right)), sum(a < 0.5 and b < 0.5 for a, b in zip(left, right))),
    )


def _effect(estimate: _PairedEstimate) -> str:
    lo, hi = estimate.interval
    return f"{100 * estimate.delta:+.2f} | [{100 * lo:+.2f}, {100 * hi:+.2f}]"


def _comparison_table(protocol: Protocol, comparisons: tuple[Comparison, ...],
                      units: list[_Unit]) -> tuple[list[str], list[tuple[str, str]]]:
    lines = [
        f"| Comparison | Pairs | Rates | First only | Second only | Δ (pp) | {protocol.confidence:.1%} CI (pp) "
        "| Sign p | Verdict |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    verdicts = []
    for comparison in comparisons:
        label = " vs ".join(comparison)
        estimate = _compare(protocol, comparison, units)
        if estimate is None:
            verdict = "insufficient pairs"
            lines.append(f"| {label} | 0 | — | — | — | — | — | — | {verdict} |")
        else:
            a, b = estimate.rates
            first_only, second_only = estimate.discordant
            verdict = comparison_verdict(estimate.pairs, protocol.min_pairs, *estimate.interval, protocol.epsilon, a, b)
            lines.append(f"| {label} | {estimate.pairs} | {a:.1%} / {b:.1%} | {first_only} | {second_only} "
                         f"| {_effect(estimate)} | {_sign_test(first_only, second_only):.6g} | {verdict} |")
        verdicts.append((label, verdict))
    return lines, verdicts


@dataclass(frozen=True)
class _Gate:
    name: str
    passed: bool
    detail: str


def _window_gate(protocol: Protocol, seeds: list[_SeedRuns]) -> _Gate:
    groups: dict[str, list[RunResult]] = defaultdict(list)
    for seed in seeds:
        for row in (*seed.valid, *seed.infra):
            groups[row.group].append(row)
    checked = over = unknown = unmetered = 0
    maxima = []
    for group, rows in sorted(groups.items()):
        window = group_window(group, protocol.small_window, protocol.big_window)
        usage = window_usage(rows, window)
        checked += len(rows)
        over += usage.over_window_rows
        unknown += usage.unknown_rows
        unmetered += usage.unmetered_calls
        maximum = "—" if usage.maximum is None else str(usage.maximum)
        maxima.append(f"{group} {maximum}/{window}")
    detail = f"{checked} rows checked ({over} over window, {unknown} unknown maxima). Unmetered calls ({unmetered})."
    if maxima:
        detail += " Maximum delivered/window " + ", ".join(maxima) + "."
    return _Gate("Window compliance", over == unknown == unmetered == 0, detail)


def _cross_window_gate(protocol: Protocol, seeds: list[_SeedRuns]) -> _Gate:
    small, big = protocol.small_window, protocol.big_window
    passing = 0
    details = []
    for seed in seeds:
        prompts, passed = cross_window(seed.valid, small, big)
        passing += passed
        observed = f"{prompts[0]}–{prompts[1]} tokens" if prompts else "no metered B0 prompt"
        details.append(f"seed-{seed.seed} {observed} ({'PASS' if passed else 'FAIL'})")
    return _Gate("Cross-window", passing == len(seeds),
                 f"{passing}/{len(seeds)} seeds satisfy {small} < input ≤ {big}. " + ", ".join(details) + ".")


def git_same_src(frozen: str, commit: str) -> bool:
    """True when ``src/`` is byte-identical at both commits (later docs/protocol commits are fine)."""
    if frozen == commit:
        return True
    result = subprocess.run(["git", "diff", "--quiet", frozen, commit, "--", "src"],
                            cwd=config.REPO_ROOT, capture_output=True)
    return result.returncode == 0


def _integrity_gate(protocol: Protocol, seeds: list[_SeedRuns],
                    same_src: Callable[[str, str], bool] = git_same_src) -> _Gate:
    pinned = sum(seed.task_hash_matches is not None for seed in seeds)
    mismatched = [f"seed-{seed.seed}" for seed in seeds if seed.task_hash_matches is False]
    details = [f"{pinned - len(mismatched)}/{pinned} pinned task hashes match ({pinned}/{len(seeds)} seeds pinned)."]
    if mismatched:
        details.append("SHA-256 mismatch for " + ", ".join(mismatched) + ".")
    dirty = wrong_commit = 0
    if protocol.code_commit:
        commits = [row.meta.get("git_commit", "") for seed in seeds for row in seed.valid]
        dirty = sum(isinstance(commit, str) and commit.endswith("+dirty") for commit in commits)
        verdicts: dict[str, bool] = {}
        for commit in commits:
            if isinstance(commit, str) and commit and commit not in verdicts:
                verdicts[commit] = same_src(protocol.code_commit, commit.removesuffix("+dirty"))
        wrong_commit = sum(not isinstance(commit, str) or not verdicts.get(commit, False) for commit in commits)
        details.append(f"{len(commits)} valid row commits checked ({wrong_commit} with src/ differing from code_commit, {dirty} dirty).")
    else:
        details.append("Code commit unset (0 row commits checked).")
    return _Gate("Protocol integrity", not (mismatched or wrong_commit or dirty), " ".join(details))


def _gates(protocol: Protocol, seeds: list[_SeedRuns], missing: list[str]) -> list[_Gate]:
    expected = sum(seed.expected for seed in seeds)
    infra = sum(len(seed.infra) for seed in seeds)
    fraction = infra / expected if expected else 0.0
    return [
        _Gate("Completeness", not missing, f"{expected - len(missing)}/{expected} expected cells present, "
              f"{len(missing)} missing."),
        _Gate("Infra fraction", fraction <= protocol.max_infra_fraction,
              f"{infra}/{expected} ({fraction:.4%}), limit {100 * protocol.max_infra_fraction:g}%."),
        _window_gate(protocol, seeds), _cross_window_gate(protocol, seeds), _integrity_gate(protocol, seeds),
    ]


def _decision(gates: list[_Gate], primary: list[tuple[str, str]]) -> tuple[str, list[str]]:
    failures = [f"{gate.name} failed." for gate in gates if not gate.passed]
    if not failures:
        if all(verdict == "non-inferior" for _, verdict in primary):
            return "ACCEPTED", []
        if any(verdict == "inferior" for _, verdict in primary):
            return "REJECTED", []
    reasons = [f"{label} — {verdict}." for label, verdict in primary if verdict != "non-inferior"]
    return "NOT DECIDED", failures + reasons


def _breakdown_lines(protocol: Protocol, units: list[_Unit]) -> list[str]:
    lines = [
        "## Breakdowns", "",
        f"| Scope | Comparison | Pairs | Δ (pp) | {protocol.confidence:.1%} CI (pp) |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    scopes = [(f"seed-{seed}", [unit for unit in units if unit.seed == seed]) for seed in sorted(protocol.seeds)]
    scopes += [(kind, [unit for unit in units if unit.kind == kind]) for kind in sorted(protocol.task_types)]
    for scope, subset in scopes:
        for pair in protocol.primary:
            estimate = _compare(protocol, pair, subset)
            label = " vs ".join(pair)
            if estimate is None:
                lines.append(f"| {scope} | {label} | 0 | — | — |")
            else:
                lines.append(f"| {scope} | {label} | {estimate.pairs} | {_effect(estimate)} |")
    return lines


def _success_lines(protocol: Protocol, units: list[_Unit]) -> list[str]:
    lines = ["## Success rates", "", "| Group | Seed | Task type | Units | Success |",
             "| --- | ---: | --- | ---: | ---: |"]
    for group, seed, kind in product(protocol.groups, sorted(protocol.seeds), sorted(protocol.task_types)):
        scores = [u.scores[group] for u in units if u.seed == seed and u.kind == kind and group in u.scores]
        rate = f"{fmean(scores):.1%}" if scores else "—"
        lines.append(f"| {group} | {seed} | {kind} | {len(scores)} | {rate} |")
    return lines


def _cost_lines(protocol: Protocol, seeds: list[_SeedRuns], units: list[_Unit]) -> list[str]:
    lines = [
        "## Cost", "", "Per-unit cost sums valid repetitions.",
        f"Total recorded in the ledgers across all attempts is ${fsum(seed.ledger_cost for seed in seeds):.6f}.", "",
        "| Group | Units | Total USD | Median per-unit USD |", "| --- | ---: | ---: | ---: |",
    ]
    for group in protocol.groups:
        costs = [unit.costs[group] for unit in units if group in unit.costs]
        typical = f"${median(costs):.6f}" if costs else "—"
        lines.append(f"| {group} | {len(costs)} | ${fsum(costs):.6f} | {typical} |")
    for baseline in ("B", "B0"):
        ratios = [u.costs["C"] / u.costs[baseline] for u in units if "C" in u.costs and u.costs.get(baseline, 0) > 0]
        typical = f"{median(ratios):.3f}" if ratios else "—"
        lines += ["", f"Median per-unit cost ratio C/{baseline} is {typical} over {len(ratios)} paired units "
                  f"with positive {baseline} cost."]
    return lines


def formal_report(protocol: Protocol, root: Path) -> str:
    seeds = [_read_seed(protocol, root, seed) for seed in sorted(protocol.seeds)]
    units = _units(seeds)
    missing = [f"seed-{seed.seed}/{run_id}" for seed in seeds for run_id in seed.missing]
    gates = _gates(protocol, seeds, missing)
    primary, verdicts = _comparison_table(protocol, protocol.primary, units)
    secondary, _ = _comparison_table(protocol, protocol.secondary, units)
    decision, reasons = _decision(gates, verdicts)
    lines = [
        "# Formal ECC report", "", f"Protocol `{protocol.name}` (SHA-256 `{protocol.sha256}`)",
        f"Root `{root}`", "", f"ECC (protocol {protocol.name}, {protocol.small_window} → {protocol.big_window}): {decision}",
    ]
    if reasons:
        lines += ["", *(f"- {reason}" for reason in reasons)]
    lines += ["", "## Validity gates", "", "| Gate | Status | Details |", "| --- | --- | --- |"]
    for gate in gates:
        lines.append(f"| {gate.name} | {'PASS' if gate.passed else 'FAIL'} | {gate.detail} |")
    if missing:
        lines += ["", f"Missing cells ({len(missing)} total, showing {min(len(missing), 20)}).", "",
                  *(f"- `{cell}`" for cell in missing[:20])]
    lines += [
        "", "## Primary comparisons", "",
        f"Each unit averages its valid repetitions. The paired bootstrap resamples within seed and task type "
        f"({protocol.n_boot} draws, {protocol.confidence:.1%} confidence). The non-inferiority margin is "
        f"{protocol.epsilon * 100:g} pp and the minimum is {protocol.min_pairs} pairs. The exact two-sided sign "
        "test counts a unit as successful at a score of at least 0.5.", "", *primary,
        "", "## Secondary comparisons", "", *secondary,
        "", *_breakdown_lines(protocol, units), "", *_success_lines(protocol, units),
        "", *_cost_lines(protocol, seeds, units), "", "## Excluded infra rows", "",
    ]
    infra = [f"- `seed-{seed.seed}/{row.run_id}` ({row.error})" for seed in seeds for row in seed.infra]
    lines.append(f"Excluded rows ({len(infra)}).")
    if infra:
        lines += ["", *infra]
    return "\n".join(lines) + "\n"
