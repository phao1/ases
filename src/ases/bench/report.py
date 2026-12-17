"""Summarize experiment outcomes and compare matched tasks across groups."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from math import comb, fsum
from pathlib import Path
from random import Random
from statistics import fmean

from ases import config
from ases.core.source_metrics import aggregate_metrics
from ases.gateway.chat import REPLY_TRUNCATED_HINT
from ases.ledger import Ledger
from ases.platform import atomic_write_text

from .schema import QA_ONLY_GROUPS, QA_TYPES, RunResult, Task, read_results, read_tasks


def bootstrap_interval(strata: Sequence[Sequence[float]], seed: int, n_boot: int, *,
                       percentiles: tuple[float, float] = (0.025, 0.975)) -> tuple[float, float]:
    """Percentile interval for paired differences, resampling within each stratum."""
    rng = Random(seed)
    sampled = sorted(
        fmean(delta for stratum in strata for delta in rng.choices(stratum, k=len(stratum)))
        for _ in range(n_boot)
    )

    def quantile(q: float) -> float:
        position = (n_boot - 1) * q
        i = int(position)
        return sampled[i] + (sampled[min(i + 1, n_boot - 1)] - sampled[i]) * (position - i)

    return quantile(percentiles[0]), quantile(percentiles[1])


MIN_PAIRS = 10  # below this a comparison is reported as a pilot, never as an ECC verdict
DEFAULT_EPSILON = 0.03
COMPARISONS = (("C", "B"), ("C", "B0"), ("C", "A"), ("B", "A"), ("C", "C1"),
               ("C1", "B"), ("C1", "A"), ("C", "R"))


REVIEW_STATS = {"conflicts": ("found", "resolved", "undecided"),
                "verification": ("checked", "kept", "dropped", "unverified")}


def review_totals(rows: Iterable[dict]) -> dict[str, dict[str, int]]:
    totals = {}
    for row in rows:
        for name, fields in REVIEW_STATS.items():
            if name in row:
                total = totals.setdefault(name, dict.fromkeys(fields, 0))
                for field in fields:
                    total[field] += row[name][field]
    return totals


def review_cells(stats: dict) -> list[str]:
    return [" / ".join(str(stats[name][field]) for field in fields) if name in stats else "—"
            for name, fields in REVIEW_STATS.items()]


def _sign_test(first_only: int, second_only: int) -> float:
    """Exact two-sided sign (McNemar) test p-value on the discordant pairs."""
    n = first_only + second_only
    if n == 0:
        return 1.0
    k = min(first_only, second_only)
    tail = sum(comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def comparison_verdict(n: int, min_pairs: int, lo: float, hi: float, eps: float,
                       rate_first: float, rate_second: float) -> str:
    if n < min_pairs:
        return "insufficient pairs"
    if rate_first == rate_second and rate_first in (0, 1):
        return "uninformative"
    if lo >= -eps:
        return "non-inferior"
    if hi < -eps:
        return "inferior"
    return "inconclusive"


def _verdict(first: str, second: str, n: int, lo: float, hi: float, eps: float,
             rate_first: float, rate_second: float) -> str:
    verdict = comparison_verdict(n, MIN_PAIRS, lo, hi, eps, rate_first, rate_second)
    if verdict == "insufficient pairs":
        return f"pilot (n<{MIN_PAIRS}): no verdict"
    if verdict == "uninformative":
        return "uninformative: both at floor" if rate_first == 0 else "uninformative: both at ceiling"
    if verdict == "non-inferior" and second in {"B", "B0"}:
        return "non-inferior (ECC holds at this sample)"
    if verdict == "inconclusive":
        return "inconclusive (CI crosses margin)"
    return verdict


@dataclass(frozen=True)
class PairedComparison:
    scope: str
    first: str
    second: str
    pairs: int
    rate_first: float
    rate_second: float
    both: int
    neither: int
    first_only: int
    second_only: int
    delta: float
    interval: tuple[float, float]
    sign_p: float
    source_metrics: dict[str, dict] = field(default_factory=dict)

    def verdict(self, eps: float) -> str:
        return comparison_verdict(self.pairs, MIN_PAIRS, *self.interval, eps, self.rate_first, self.rate_second)


def paired_comparisons(tasks: list[Task], results: list[RunResult], *, seed: int = 0, n_boot: int = 2000,
                       scopes: Sequence[str] | None = None,
                       comparisons: Sequence[tuple[str, str]] = COMPARISONS) -> Iterable[PairedComparison]:
    """Compare matched tasks using their mean success over repetitions."""
    scores: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    sources: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in results:
        if row.success is not None:
            scores[row.group][row.task_id].append(row.success)
            if isinstance(metrics := row.meta.get("source_metrics"), dict):
                sources[row.group, row.task_id].append(metrics)
    if scopes is None:
        scopes = [*sorted({t.type for t in tasks}), "Overall"]
    for scope in scopes:
        for first, second in comparisons:
            if second in QA_ONLY_GROUPS and scope != "Overall" and scope not in QA_TYPES:
                continue
            common = sorted(t.id for t in tasks
                            if (scope == "Overall" or t.type == scope)
                            and (second not in QA_ONLY_GROUPS or t.type in QA_TYPES)
                            and t.id in scores[first] and t.id in scores[second])
            if not common:
                continue
            a = [fmean(scores[first][key]) for key in common]
            b = [fmean(scores[second][key]) for key in common]
            deltas = [x - y for x, y in zip(a, b)]
            only_a = sum(x >= 0.5 > y for x, y in zip(a, b))
            only_b = sum(y >= 0.5 > x for x, y in zip(a, b))
            yield PairedComparison(
                scope, first, second, len(common), fmean(a), fmean(b),
                sum(x >= 0.5 and y >= 0.5 for x, y in zip(a, b)), sum(x < 0.5 and y < 0.5 for x, y in zip(a, b)),
                only_a, only_b, fmean(deltas), bootstrap_interval([deltas], seed, n_boot), _sign_test(only_a, only_b),
                {group: aggregate_metrics(m for key in common for m in sources.get((group, key), ()))
                 for group in (first, second) if any((group, key) in sources for key in common)},
            )


def _comparison_lines(tasks: list[Task], results: list[RunResult], eps: float,
                      seed: int, n_boot: int) -> list[str]:
    lines = [
        "## Paired comparisons", "",
        f"Each task contributes its mean over repetitions. The paired bootstrap uses {n_boot} "
        f"resamples of the common tasks. Non-inferiority margin ε = {eps * 100:g} pp. "
        f"Comparisons with fewer than {MIN_PAIRS} paired tasks are pilots and get no verdict; "
        "a comparison where both groups are at floor or ceiling is uninformative. "
        "Both✓/Both✗/first-only/second-only count tasks (task mean ≥ 0.5 = success); "
        "p is the exact two-sided sign test on the discordant tasks.", "",
        "| Scope | Comparison | Paired | Rates | Both✓ | Both✗ | First only | Second only "
        "| Δ (pp) | 95% CI (pp) | Sign p | Verdict |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |",
    ]
    for pair in paired_comparisons(tasks, results, seed=seed, n_boot=n_boot):
        lo, hi = pair.interval
        verdict = _verdict(pair.first, pair.second, pair.pairs, lo, hi, eps, pair.rate_first, pair.rate_second)
        lines.append(
            f"| {pair.scope} | {pair.first} vs {pair.second} | {pair.pairs} | "
            f"{pair.rate_first:.0%} / {pair.rate_second:.0%} | {pair.both} | {pair.neither} | "
            f"{pair.first_only} | {pair.second_only} | {100*pair.delta:+.1f} "
            f"| [{100*lo:+.1f}, {100*hi:+.1f}] | {pair.sign_p:.2f} | {verdict} |")
    if any(row.group == "R" and row.success is not None for row in results):
        lines.extend(["", "C vs R is a secondary comparison on QA tasks."])
    return lines


def latest_results(results: Iterable[RunResult]) -> dict[str, RunResult]:
    """The last row for a run ID supersedes earlier attempts."""
    return {row.run_id: row for row in results}


def split_infra(results: Iterable[RunResult]) -> tuple[list[RunResult], list[RunResult]]:
    valid, infra = [], []
    for row in results:
        (infra if row.error.startswith("infra:") else valid).append(row)
    return valid, sorted(infra, key=lambda row: row.run_id)


def group_window(group: str, small: int, big: int) -> int:
    return big if group in {"B", "B0"} else small


@dataclass(frozen=True)
class WindowUsage:
    maximum: int | None
    unknown_rows: int
    over_window_rows: int
    unmetered_calls: int


def window_usage(rows: Iterable[RunResult], window: int) -> WindowUsage:
    maxima = []
    unknown = unmetered = 0
    for row in rows:
        accepted = row.meta.get("max_delivered_tokens", row.meta.get("accepted_max_prompt_tokens"))
        if accepted is not None:
            maxima.append(accepted)
        elif not row.rejected_calls:
            maxima.append(row.max_prompt_tokens)
        else:
            unknown += 1  # Legacy records only kept the combined maximum.
        unmetered += int(row.meta.get("unmetered_calls", 0))
    return WindowUsage(max(maxima, default=None), unknown, sum(n > window for n in maxima), unmetered)


def cross_window(results: Iterable[RunResult], small: int, big: int) -> tuple[tuple[int, int] | None, bool]:
    whole = [row.max_prompt_tokens for row in results if row.group == "B0" and row.max_prompt_tokens]
    if not whole:
        return None, False
    lo, hi = min(whole), max(whole)
    return (lo, hi), small < lo and hi <= big


def _window_lines(results: list[RunResult], small: int, big: int) -> list[str]:
    lines = [
        "## Window compliance", "",
        "| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    grouped: dict[tuple[str, int], list[RunResult]] = defaultdict(list)
    for row in results:
        window = int(row.meta.get("window", group_window(row.group, small, big)))
        grouped[row.group, window].append(row)
    for (group, window), rows in sorted(grouped.items()):
        usage = window_usage(rows, window)
        if (usage.maximum or 0) > window:
            status = "**EXCEEDS WINDOW**"
        elif usage.unknown_rows:
            status = "Incomplete accepted usage"
        else:
            status = "Within window" if usage.maximum else "No accepted usage recorded"
        shown = str(usage.maximum) if usage.maximum is not None else "—"
        if usage.unmetered_calls:
            status += " (unmetered calls present: compliance unproven)"
        if estimated := sum(row.meta.get("estimated_usage_calls", 0) for row in rows):
            status += f" ({estimated} calls used token estimates)"
        lines.append(f"| {group} | {window} | {shown} | {usage.unmetered_calls} | {status} |")
    prompt_range, crosses = cross_window(results, small, big)
    if prompt_range:
        lo, hi = prompt_range
        label = ("Whole-repo input sent to B0 (includes estimates)"
                 if any(row.group == "B0" and row.meta.get("estimated_usage_calls") for row in results)
                 else "Whole-repo input actually sent to B0")
        lines += ["", f"{label}: {lo}–{hi} tokens. "
                  f"Cross-window condition {small} < input ≤ {big}: "
                  + ("satisfied." if crosses else "**VIOLATED** — this sample does not test the window gap.")]
    return lines


def _cost_lines(results: list[RunResult]) -> list[str]:
    by = defaultdict(dict)
    for row in results:
        by[row.task_id].setdefault(row.group, []).append(row.cost_usd)
    lines = []
    for first, second in (("C", "B"), ("C", "A"), ("C1", "B")):
        ratios = sorted(fmean(g[first]) / fmean(g[second]) for g in by.values()
                        if first in g and second in g and fmean(g[second]) > 0)
        if ratios:
            lines.append(f"Per-task cost ratio {first}/{second}: median {ratios[len(ratios) // 2]:.2f}, "
                         f"max {ratios[-1]:.2f} over {len(ratios)} tasks.")
    return lines


def build_report(tasks: list[Task], results: list[RunResult], *, eps: float = DEFAULT_EPSILON,
                 seed: int = 0, n_boot: int = 2000, ledger: Ledger | None = None,
                 small_window: int = config.SMALL_WINDOW, big_window: int = config.BIG_WINDOW) -> str:
    if n_boot < 1 or eps < 0:
        raise ValueError("Expected positive n_boot and nonnegative epsilon")
    task_types = {task.id: task.type for task in tasks}
    latest = latest_results(results).values()
    results, infra = split_infra(latest)
    grouped: dict[tuple[str, str], list[RunResult]] = defaultdict(list)
    for row in results:
        grouped[row.group, task_types[row.task_id]].append(row)
    lines = [
        "# ASES experiment report", "", "## Outcomes by group and task type", "",
        "| Group | Type | Runs | Success | Mean USD | Mean seconds | Mean calls "
        "| Max prompt (all calls) | Rejected calls |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for (group, kind), rows in sorted(grouped.items()):
        scores = [row.success for row in rows if row.success is not None]
        rate = f"{fmean(scores):.1%}" if scores else "—"
        lines.append(f"| {group} | {kind} | {len(rows)} | {rate} "
                     f"| {fmean(r.cost_usd for r in rows):.6f} | {fmean(r.secs for r in rows):.2f} "
                     f"| {fmean(r.n_calls for r in rows):.2f} | {max(r.max_prompt_tokens for r in rows)} "
                     f"| {sum(r.rejected_calls for r in rows)} |")
    infra_reason = "infrastructure reasons" if any(row.group == "R" for row in infra) else "provider-side reasons"
    lines += ["", *_comparison_lines(tasks, results, eps, seed, n_boot),
              "", *_window_lines(results, small_window, big_window), "",
              "## Infrastructure errors", "",
              (f"{len(infra)} runs failed for {infra_reason} and are excluded from every table "
               "above (they are re-run on resume): " + ", ".join(f"{r.run_id} ({r.error[7:]})" for r in infra)
               if infra else "None."), "", "## Cost", "",
              f"Total recorded in results: ${fsum(r.cost_usd for r in results):.6f}.",
              *_cost_lines(results)]
    if ledger is not None:
        lines.append(f"Total recorded in the ledger: ${ledger.total_cost():.6f}.")
    audited = [row for row in latest if row.group in {"A", "B"} and "outside_access" in row.meta]
    if audited:
        count = sum(bool(row.meta["outside_access"]) for row in audited)
        lines += ["", f"Local A/B runs with outside access attempts: {count} / {len(audited)}."]
    if cut_off := [row.run_id for row in results if REPLY_TRUNCATED_HINT in row.error]:
        lines += ["", "## Truncated replies", "",
                  "These calls reached the output limit before returning an answer. Raise `max_output` or disable thinking.",
                  "", *(f"- `{run_id}`" for run_id in cut_off)]
    reviews = [(group, kind, totals) for (group, kind), rows in sorted(grouped.items())
               if (totals := review_totals(row.meta for row in rows))]
    if reviews:
        lines.extend(["", "## Answer review", "",
                      "| Group | Type | Conflicts (found / resolved / undecided) | Verification (checked / kept / dropped / unverified) |",
                      "| --- | --- | --- | --- |"])
        lines.extend("| " + " | ".join((group, kind, *review_cells(totals))) + " |" for group, kind, totals in reviews)
    return "\n".join(lines) + "\n"


def write_report(exp_dir: Path) -> Path:
    manifest = json.loads((exp_dir / "exp.json").read_text(encoding="utf-8"))
    task_path = Path(manifest["tasks"])
    if not task_path.is_absolute() and (exp_dir / task_path).is_file():
        task_path = exp_dir / task_path
    results_path = exp_dir / "results.jsonl"
    ledger_path = exp_dir / "ledger.jsonl"
    report = build_report(
        read_tasks(task_path), read_results(results_path) if results_path.exists() else [],
        ledger=Ledger(ledger_path) if ledger_path.exists() else None,
        small_window=manifest.get("small_window", config.SMALL_WINDOW),
        big_window=manifest.get("big_window", config.BIG_WINDOW),
    )
    return write_markdown(exp_dir / "report.md", report)


def write_markdown(path: Path, report: str) -> Path:
    atomic_write_text(path, report)
    return path
