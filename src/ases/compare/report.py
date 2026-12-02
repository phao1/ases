"""Shared live and finished comparison views and the downloadable report."""

import re
from collections import Counter
from collections.abc import Sequence

from ases.bench.schema import RunResult
from ases.call_chart import MAX_CALLS, call_series, chart_svg, sample_calls
from ases.ledger import summarize


def trace_view(trace: Sequence[dict]) -> list[dict]:
    steps = []
    for index, item in enumerate(trace, 1):
        detail = item.get("detail")
        if detail is None:
            args = item.get("args") or {}
            detail = " · ".join(str(value) for key, value in args.items() if key not in {"old", "new", "content"})
            if "value" in item:
                detail = str(item["value"])
        steps.append({"step": index, "action": item["action"], "detail": detail[:300]})
    return steps


def group_view(group: str, state: str, window: int, entries: list[dict], *,
               row: RunResult | None = None, trace: Sequence[dict] = ()) -> dict:
    summary = summarize(entries)
    series = call_series(entries)
    delivered = [used for _, used, state in series if state == "delivered" and used is not None]
    maximum = max(delivered, default=None)
    compliant = None
    if maximum is not None:
        compliant = False if maximum > window else True if not summary["unmetered"] else None
    meta = row.meta if row else {}
    steps = trace_view(meta.get("trace", trace))
    view = {
        "group": group, "state": state, "status": state, "window": window,
        "calls": summary["n_calls"], "call_count": len(series), "usd": summary["cost_usd"],
        "unmetered": summary["unmetered"], "rejected_calls": summary["rejected"],
        "seconds": row.secs if row else 0.0,
        "max_delivered": maximum, "window_compliant": compliant,
        "series": series, "trace": steps, "trace_count": len(steps), "map_tokens": meta.get("map_tokens"),
    }
    if row is not None:
        if state in {"completed", "failed"}:
            view["status"] = ("infra" if row.error.startswith("infra:") else "error" if row.error else
                              "ungraded" if row.success is None else "pass" if row.success else "fail")
        view.update(success=row.success, answer=row.answer_text, error=row.error,
                    test=meta.get("test"), files_changed=meta.get("files_changed", []),
                    diff=meta.get("diff", ""), diff_stat=meta.get("diff_stat", ""),
                    diff_truncated=meta.get("diff_truncated", False), skipped_files=meta.get("skipped_files", []),
                    call_series=entries)
    return view


def add_charts(groups: list[dict], small: int, big: int) -> list[dict]:
    ceiling = max(small, big, *(max((used or 0 for _, used, _ in run["series"]), default=0) for run in groups))
    for run in groups:
        series = sample_calls(run["series"], MAX_CALLS)
        run["series"] = series
        run["chart"] = chart_svg(run["group"], run["window"], run["call_count"], series, ceiling, small) if series else None
    return groups


def comparison_report(job: dict, rows: dict[str, RunResult], status: str) -> dict:
    spec = job["spec"]
    views = add_charts([
        group_view(group, state["status"], state["window"], rows[group].meta["call_series"], row=rows[group])
        for group, state in job["groups"].items()
    ], spec["small_window"], spec["big_window"])
    by_group = {run["group"]: run for run in views}
    c, b = by_group["C"], by_group.get("B")

    def ratio(metric: str) -> float | None:
        if b and c["state"] == b["state"] == "completed" and b[metric] > 0:
            return c[metric] / b[metric]
        return None

    outcomes = ", ".join(f"{run['group']} {outcome(run)}" for run in views)
    window = c["window"]
    if c["window_compliant"] is True:
        takeaway = f"C delivered up to {c['max_delivered']:,} tokens per call within its {window:,}-token window. {outcomes}."
    else:
        takeaway = f"C window check: {window_status(c)}. {outcomes}."
    return {"id": job["id"], "status": status, "spec": spec, "repo": job.get("repo"),
            "baseline": job.get("baseline"), "error": job.get("error", ""), "groups": views,
            "cost_usd": sum(run["usd"] for run in views),
            "ratios": {"cost_c_over_b": ratio("usd"), "seconds_c_over_b": ratio("seconds")}, "takeaway": takeaway,
            "c_trace": {"map_tokens": c["map_tokens"], "steps": c["trace"],
                        "actions": dict(Counter(step["action"] for step in c["trace"]))}}


def outcome(run: dict) -> str:
    return {"pass": "passed", "fail": "failed tests", "ungraded": "ungraded", "infra": "infra failure",
            "error": "failed", "budget_exhausted": "budget exhausted"}.get(run["status"], run["status"])


def window_status(run: dict) -> str:
    if run["window_compliant"] is False:
        return "over window"
    if run["unmetered"]:
        return "unknown (unmetered calls)"
    return {True: "within window", False: "over window", None: "no metered delivery"}[run["window_compliant"]]


def _block(text: str, language: str = "text") -> str:
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return f"{fence}{language}\n{text.rstrip()}\n{fence}"


def _test_text(test: dict) -> str:
    if test["timed_out"]:
        return "Timed out."
    return f"Exit code {test['exit_code']}." if test["exit_code"] is not None else "No exit code recorded."


def markdown(report: dict) -> str:
    spec = report["spec"]
    lines = ["# Repository comparison", "", report["takeaway"], "",
             f"Job `{report['id']}` · {report['status']} · {spec['mode']}", ""]
    if report["repo"]:
        lines.extend([f"Pristine tree SHA-256 `{report['repo']['tree_sha256']}`", ""])
    if report["error"]:
        lines.extend([_block(report["error"]), ""])
    lines.extend(["## Task", "", _block(spec["prompt"]), "", "## Outcomes", "",
                  "| Group | Outcome | Calls | USD | Seconds | Max delivered / window | Unmetered | Window check |",
                  "|---|---|---:|---:|---:|---:|---:|---|"])
    for run in report["groups"]:
        peak = f"{run['max_delivered']:,}" if run["max_delivered"] is not None else "—"
        lines.append(f"| {run['group']} | {outcome(run)} | {run['calls']} | {run['usd']:.6f} | "
                     f"{run['seconds']:.2f} | {peak} / {run['window']:,} | {run['unmetered']} | {window_status(run)} |")
    lines.extend(["", f"Total USD {report['cost_usd']:.6f} / {spec['budget_usd']:.6f} cap.", ""])
    if any(entry.get("cost_estimated") for run in report["groups"] for entry in run["call_series"]):
        lines.extend(["Charges for unmetered replies use the reserved upper bound.", ""])
    for label, value in zip(("Cost C/B", "Time C/B"), report["ratios"].values(), strict=True):
        if value is not None:
            lines.append(f"- {label} = {value:.3f}×")
    if test := report["baseline"]:
        lines.extend(["", "## Baseline test on the pristine tree", "", _test_text(test), "", _block(test["output"])])
    if trace := report["c_trace"]["steps"]:
        lines.extend(["", "## C step trace", ""])
        if report["c_trace"]["map_tokens"] is not None:
            lines.extend([f"Repository map {report['c_trace']['map_tokens']:,} estimated tokens.", ""])
        lines.extend(f"{step['step']}. {step['action']} {' '.join(step['detail'].splitlines())}".rstrip() for step in trace)
    for run in report["groups"]:
        lines.extend(["", f"## {run['group']}", "", "### Final message", "", _block(run["answer"] or "—")])
        if run["error"]:
            lines.extend(["", _block(run["error"])])
        if test := run["test"]:
            lines.extend(["", "### Test", "", _test_text(test), "", _block(test["output"])])
        if run["diff_stat"]:
            lines.extend(["", "### Changes", "", _block(run["diff_stat"]), "", _block(run["diff"], "diff")])
            if run["diff_truncated"]:
                lines.extend(["", "Diff truncated at 200 KB."])
        if run["skipped_files"]:
            lines.extend(["", "### Files skipped from the whole-repository prompt", "", _block("\n".join(run["skipped_files"]))])
        if run["series"]:
            lines.extend(["", "### Per-call tokens", "",
                          "| Call | Prompt | Completion | Cached input | State |", "|---:|---:|---:|---:|---|"])
            for ordinal, used, state in run["series"]:
                entry = run["call_series"][ordinal - 1]
                usage = [str(entry.get(field, 0)) if used is not None else "—"
                         for field in ("prompt_tokens", "completion_tokens", "cache_hit")]
                lines.append(f"| {ordinal} | {' | '.join(usage)} | {state} |")
            if len(run["series"]) < run["call_count"]:
                lines.extend(["", "The full call series is in `report.json`."])
    return "\n".join(lines) + "\n"
