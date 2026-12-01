"""Summarize experiment outcomes and compare matched tasks across groups."""

from __future__ import annotations

import json
from collections import defaultdict
from math import comb, fsum
from pathlib import Path
from random import Random
from statistics import fmean
from tempfile import NamedTemporaryFile

from ases import config
from ases.ledger import Ledger

from .schema import QA_TYPES, RunResult, Task, read_results, read_tasks


def _interval(deltas: list[float], seed: int, n_boot: int) -> tuple[float, float]:
    """Percentile interval for the mean of the paired, task-level differences."""
    rng = Random(seed)
    sampled = sorted(fmean(rng.choices(deltas, k=len(deltas))) for _ in range(n_boot))

    def quantile(q: float) -> float:
        position = (n_boot - 1) * q
        i = int(position)
        return sampled[i] + (sampled[min(i + 1, n_boot - 1)] - sampled[i]) * (position - i)

    return quantile(0.025), quantile(0.975)


MIN_PAIRS = 10  # below this a comparison is reported as a pilot, never as an ECC verdict
COMPARISONS = (("C", "B"), ("C", "B0"), ("C", "A"), ("B", "A"), ("C", "C1"), ("C1", "B"), ("C1", "A"))


def _sign_test(first_only: int, second_only: int) -> float:
    """Exact two-sided sign (McNemar) test p-value on the discordant pairs."""
    n = first_only + second_only
    if n == 0:
        return 1.0
    k = min(first_only, second_only)
    tail = fsum(comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def _verdict(first: str, second: str, n: int, lo: float, hi: float, eps: float,
             rate_first: float, rate_second: float) -> str:
    if n < MIN_PAIRS:
        return f"pilot (n<{MIN_PAIRS}): no verdict"
    if rate_first == rate_second == 0:
        return "uninformative: both at floor"
    if rate_first == rate_second == 1:
        return "uninformative: both at ceiling"
    if lo >= -eps:
        return "non-inferior" + (" (ECC holds at this sample)" if second in {"B", "B0"} else "")
    if hi < -eps:
        return "inferior"
    return "inconclusive (CI crosses margin)"


def _comparison_lines(tasks: list[Task], results: list[RunResult], eps: float,
                      seed: int, n_boot: int) -> list[str]:
    scores: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    for row in results:
        scores[row.group][row.task_id].append(row.success)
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
    for scope in [*sorted({t.type for t in tasks}), "Overall"]:
        for first, second in COMPARISONS:
            if second == "B0" and scope != "Overall" and scope not in QA_TYPES:
                continue
            common = sorted(t.id for t in tasks
                            if (scope == "Overall" or t.type == scope)
                            and (second != "B0" or t.type in QA_TYPES)
                            and t.id in scores[first] and t.id in scores[second])
            if not common:
                continue
            comparison = f"{first} vs {second}"
            a = [fmean(scores[first][key]) for key in common]
            b = [fmean(scores[second][key]) for key in common]
            deltas = [x - y for x, y in zip(a, b)]
            lo, hi = _interval(deltas, seed, n_boot)
            both = sum(x >= 0.5 and y >= 0.5 for x, y in zip(a, b))
            neither = sum(x < 0.5 and y < 0.5 for x, y in zip(a, b))
            only_a = sum(x >= 0.5 > y for x, y in zip(a, b))
            only_b = sum(y >= 0.5 > x for x, y in zip(a, b))
            verdict = _verdict(first, second, len(common), lo, hi, eps, fmean(a), fmean(b))
            lines.append(
                f"| {scope} | {comparison} | {len(common)} | {fmean(a):.0%} / {fmean(b):.0%} "
                f"| {both} | {neither} | {only_a} | {only_b} | {100*fmean(deltas):+.1f} "
                f"| [{100*lo:+.1f}, {100*hi:+.1f}] | {_sign_test(only_a, only_b):.2f} | {verdict} |")
    return lines


def _window_lines(results: list[RunResult], small: int, big: int) -> list[str]:
    lines = [
        "## Window compliance", "",
        "| Group | Window | Max delivered (prompt+completion) | Unmetered calls | Status |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    grouped: dict[tuple[str, int], list[RunResult]] = defaultdict(list)
    for row in results:
        window = int(row.meta.get("window", big if row.group in {"B", "B0"} else small))
        grouped[row.group, window].append(row)
    for (group, window), rows in sorted(grouped.items()):
        maxima = []
        unknown = False
        for row in rows:
            accepted = row.meta.get("max_delivered_tokens", row.meta.get("accepted_max_prompt_tokens"))
            if accepted is not None:
                maxima.append(accepted)
            elif not row.rejected_calls:
                maxima.append(row.max_prompt_tokens)
            else:
                unknown = True  # Legacy records only kept the combined maximum.
        largest = max(maxima, default=0)
        if largest > window:
            status = "**EXCEEDS WINDOW**"
        elif unknown:
            status = "Incomplete accepted usage"
        else:
            status = "Within window" if largest else "No accepted usage recorded"
        shown = str(largest) if maxima else "—"
        unmetered = sum(int(row.meta.get("unmetered_calls", 0)) for row in rows)
        if unmetered:
            status += " (unmetered calls present: compliance unproven)"
        lines.append(f"| {group} | {window} | {shown} | {unmetered} | {status} |")
    whole = [r.max_prompt_tokens for r in results if r.group == "B0" and r.max_prompt_tokens]
    if whole:
        crosses = small < min(whole) and max(whole) <= big
        lines += ["", f"Whole-repo input actually sent to B0: {min(whole)}–{max(whole)} tokens. "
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


def build_report(tasks: list[Task], results: list[RunResult], *, eps: float = 0.03,
                 seed: int = 0, n_boot: int = 2000, ledger: Ledger | None = None,
                 small_window: int = config.SMALL_WINDOW, big_window: int = config.BIG_WINDOW) -> str:
    if n_boot < 1 or eps < 0:
        raise ValueError("Expected positive n_boot and nonnegative epsilon")
    task_types = {task.id: task.type for task in tasks}
    latest = {row.run_id: row for row in results}           # a resumed re-run supersedes
    infra = sorted((r for r in latest.values() if r.error.startswith("infra:")), key=lambda r: r.run_id)
    results = [r for r in latest.values() if not r.error.startswith("infra:")]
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
        lines.append(f"| {group} | {kind} | {len(rows)} | {fmean(r.success for r in rows):.1%} "
                     f"| {fmean(r.cost_usd for r in rows):.6f} | {fmean(r.secs for r in rows):.2f} "
                     f"| {fmean(r.n_calls for r in rows):.2f} | {max(r.max_prompt_tokens for r in rows)} "
                     f"| {sum(r.rejected_calls for r in rows)} |")
    lines += ["", *_comparison_lines(tasks, results, eps, seed, n_boot),
              "", *_window_lines(results, small_window, big_window), "",
              "## Infrastructure errors", "",
              (f"{len(infra)} runs failed for provider-side reasons and are excluded from every table "
               "above (they are re-run on resume): " + ", ".join(f"{r.run_id} ({r.error[7:]})" for r in infra)
               if infra else "None."), "", "## Cost", "",
              f"Total recorded in results: ${fsum(r.cost_usd for r in results):.6f}.",
              *_cost_lines(results)]
    if ledger is not None:
        lines.append(f"Total recorded in the ledger: ${ledger.total_cost():.6f}.")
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
    path = exp_dir / "report.md"
    with NamedTemporaryFile("w", encoding="utf-8", dir=exp_dir, delete=False) as tmp:
        tmp.write(report)
    Path(tmp.name).replace(path)
    return path
