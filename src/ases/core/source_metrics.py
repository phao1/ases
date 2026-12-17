"""Address-based diagnostics shared by the solver, offline replay and paired reports."""

from __future__ import annotations

from collections.abc import Iterable
from statistics import fmean

from ases.core.handoff import Address

COUNTS = ("expansions", "max_depth", "location_cost", "unused_expansions",
          "retrievals", "retrieval_hits", "retrieval_tokens", "wasted_tokens", "repeat_retrievals")
RATES = {"unused_expansion_rate": ("unused_expansions", "expansions"),
         "retrieval_hit_rate": ("retrieval_hits", "retrievals"),
         "wasted_token_share": ("wasted_tokens", "retrieval_tokens")}


def hits_evidence(ranges: Iterable[Address], evidence: tuple[Address, ...]) -> bool:
    """Compare resolved, inclusive file ranges. An unbounded file covers all its lines."""
    return any(span.overlaps(cited) for span in ranges for cited in evidence)


def source_steps(meta: dict) -> list[dict]:
    """Project only source operations for local execution logs."""
    return [{key: step[key] for key in ("step", "expansion", "retrieval") if key in step}
            for step in meta.get("trace", ()) if "expansion" in step or "retrieval" in step]


def numeric_metrics(record: dict) -> dict:
    """Project only bounded numeric fields. Never export source paths in a summary."""
    result = {key: value for key in COUNTS if type(value := record.get(key)) is int and 0 <= value < 2**63}
    for key, (part, total) in RATES.items():
        if part in result and total in result and result[part] <= result[total]:
            result[key] = result[part] / result[total] if result[total] else None
    if "expansions" in result:
        result.setdefault("location_cost", None)
    return result


def summarize_steps(steps: Iterable[dict]) -> dict:
    """Count operations, including repeated visits, in execution order."""
    expansions, reads = [], []
    for step in steps:
        if "expansion" in step:
            expansions.append(step["expansion"])
        if "retrieval" in step:
            reads.append(step["retrieval"])
    # Browsing the root or a cluster is progress, but has not reached a region yet.
    cost = next((i for i, e in enumerate(expansions, 1)
                 if e["used"] and e["kind"] not in ("root", "cluster")), None)
    return numeric_metrics({
        "expansions": len(expansions), "max_depth": max((e["depth"] for e in expansions), default=0),
        "location_cost": cost, "unused_expansions": sum(not e["used"] for e in expansions),
        "retrievals": len(reads), "retrieval_hits": sum(r["hit"] for r in reads),
        "retrieval_tokens": sum(r["tokens"] for r in reads),
        "wasted_tokens": sum(r["tokens"] for r in reads if not r["hit"]),
        "repeat_retrievals": len(reads) - len({r["address"] for r in reads}),
    })


def aggregate_metrics(records: Iterable[dict]) -> dict:
    """Pool counts, never averaging ratios or imputing a missing observation as zero."""
    rows = [numeric_metrics(record) for record in records]
    result = {}
    for key in COUNTS:
        values = [row[key] for row in rows if row.get(key) is not None]
        if key in ("expansions", "retrievals", "location_cost", "retrieval_hits", "wasted_tokens"):
            result[key + "_known_runs"] = len(values)
        combine = max if key == "max_depth" else fmean if key == "location_cost" else sum
        result[key] = combine(values) if values else None
    for key, (part, total) in RATES.items():
        measured = [row for row in rows if key in row]
        denominator = sum(row[total] for row in measured)
        result[key] = sum(row[part] for row in measured) / denominator if denominator else None
    return result
