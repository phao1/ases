"""Query a region directory in parallel and combine the experts' findings."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ases import tokens
from ases.core.experts import RegionAnswer, ask_region
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMClient, LLMError

if TYPE_CHECKING:
    from ases.core.orchestrator import Index

LEAD_OUTPUT = 1200
MAX_LEAD_DEPTH = 4
LEAD_SYSTEM = """Combine the supplied findings into one JSON object:
{"candidates": [{"candidate": "exact input name", "evidence": ["file:line"], "regions": ["r0"]}]}.
Return the union of the inputs. Merge identical candidate names and deduplicate their file:line
evidence and region IDs. Copy these values exactly. Include every candidate and do not add any."""
_NO_FINDINGS = re.compile(
    r"(?:none|no (?:findings|candidates|violations|anomalies|issues|matches)(?: found)?"
    r"(?: here| (?:in|within|from) (?:this|the) region(?: r\d+)?)?)[.!]?", re.IGNORECASE,
)


@dataclass(frozen=True)
class Candidate:
    candidate: str
    evidence: tuple[str, ...]
    regions: tuple[str, ...]


@dataclass(frozen=True)
class SweepResult:
    text: str
    batches: int


def _evidence(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _findings(region: str, data: dict) -> tuple[list[Candidate], bool]:
    evidence = _evidence(data.get("evidence"))
    records = data.get("candidates")
    found = []
    if isinstance(records, list):
        for item in records:
            if isinstance(item, dict) and isinstance(name := item.get("candidate"), str) and name.strip():
                found.append(Candidate(name.strip(), _evidence(item.get("evidence")) or evidence, (region,)))
    if found:
        return found, False

    answer = data.get("answer")
    answer = answer.strip() if isinstance(answer, str) else ""
    if not evidence and _NO_FINDINGS.fullmatch(answer):
        return [], True
    if answer or evidence:
        return [Candidate(answer or "Unnamed finding", evidence, (region,))], False
    return [], False


def _union(candidates: list[Candidate]) -> dict[str, Candidate]:
    merged: dict[str, Candidate] = {}
    for candidate in candidates:
        name = candidate.candidate
        if name in merged:
            prior = merged[name]
            candidate = Candidate(name, tuple(dict.fromkeys(prior.evidence + candidate.evidence)),
                                  tuple(dict.fromkeys(prior.regions + candidate.regions)))
        else:
            candidate = Candidate(name, tuple(dict.fromkeys(candidate.evidence)), candidate.regions)
        merged[name] = candidate
    return merged


def lead_batches(candidates: list[Candidate], window: int) -> Iterator[tuple[list[Candidate], str | None]]:
    """Pack in input order. An oversized record travels unchanged through the reduction."""
    budget = window - LEAD_OUTPUT - tokens.estimate(LEAD_SYSTEM) - 300 - tokens.estimate("[]")
    batch, rows, used = [], [], 0
    for candidate in candidates:
        row = json.dumps(asdict(candidate), ensure_ascii=False, separators=(",", ":"))
        cost = tokens.estimate(row + ",")
        if batch and used + cost > budget:
            yield batch, "[" + ",".join(rows) + "]"
            batch, rows, used = [], [], 0
        if cost > budget:
            yield [candidate], None
        else:
            batch.append(candidate)
            rows.append(row)
            used += cost
    if batch:
        yield batch, "[" + ",".join(rows) + "]"


def _reduce(batch: list[Candidate], payload: str, llm: LLMClient, run_id: str,
            window: int) -> tuple[list[Candidate], str]:
    expected = _union(batch)
    try:
        reply = llm.chat([{"role": "system", "content": LEAD_SYSTEM},
                          {"role": "user", "content": payload}],
                         run_id=f"{run_id}.lead", window=window, max_tokens=LEAD_OUTPUT, json_mode=True)
        data = json.loads(reply.text)
    except ContextOverflow:
        return list(expected.values()), "context overflow"
    except (BudgetExhausted, LLMError, OSError, ValueError, RecursionError) as exc:
        return list(expected.values()), type(exc).__name__
    records = data.get("candidates") if isinstance(data, dict) else None
    if not isinstance(records, list):
        return list(expected.values()), "unstructured lead response"

    accepted = []
    for record in records:
        name = record.get("candidate") if isinstance(record, dict) else None
        if isinstance(name, str) and name in expected:
            # Recover exact provenance from the inputs. Also retain any candidates the lead omitted.
            accepted.append(expected.pop(name))
    accepted.extend(expected.values())
    return accepted, ""


def _observation(regions: list[str], empty: int, failures: list[str],
                 candidates: list[Candidate]) -> tuple[str, list[str]]:
    header = (f"Regions asked ({len(regions)}): {', '.join(regions)}\n"
              f"{empty} regions: no findings\n"
              f"Failures: {', '.join(failures) or 'none'}\nCandidates:")
    rows = [f"\n- {c.candidate} ({', '.join(c.regions)}) — "
            f"{', '.join(c.evidence) or '(no evidence)'}" for c in candidates]
    return header, rows


def sweep(idx: Index, workdir: Path, question: str, *, llm: LLMClient, run_id: str,
          window: int, observation_budget: int) -> SweepResult:
    try:
        concurrency = int(os.environ.get("ASES_SWEEP_CONCURRENCY", "2"))
    except ValueError as exc:
        raise ValueError("ASES_SWEEP_CONCURRENCY must be a positive integer") from exc
    if concurrency < 1:
        raise ValueError("ASES_SWEEP_CONCURRENCY must be a positive integer")

    def ask(region: str) -> RegionAnswer:
        try:
            return ask_region(idx, workdir, region, question, llm=llm, run_id=run_id,
                              window=window, for_sweep=True)
        except (BudgetExhausted, LLMError, OSError, RecursionError) as exc:
            return RegionAnswer({}, type(exc).__name__)

    regions = [r.id for r in idx.regions]
    candidates = []
    failures = []
    empty = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for region, answer in zip(regions, pool.map(ask, regions), strict=True):
            found, no_findings = _findings(region, answer.data)
            candidates.extend(found)
            empty += no_findings
            if answer.error or (not found and not no_findings):
                failures.append(f"{region}: {answer.error or 'empty expert response'}")

    batches = 0
    for depth in range(1, MAX_LEAD_DEPTH + 1):
        header, rows = _observation(regions, empty, failures, candidates)
        if tokens.estimate(header + "".join(rows)) <= observation_budget:
            break
        reduced = []
        starting_batches = batches
        for batch, payload in lead_batches(candidates, window):
            if payload is None:
                reduced.extend(batch)
                continue
            batches += 1
            merged, error = _reduce(batch, payload, llm, run_id, window)
            reduced.extend(merged)
            if error:
                failures.append(f"lead level {depth} batch {batches}: {error}")
        if batches == starting_batches:
            break
        candidates = reduced

    header, rows = _observation(regions, empty, failures, list(_union(candidates).values()))
    text = header + "".join(rows)
    if tokens.estimate(text) > observation_budget:
        marker = "\n[...truncated: additional sweep results omitted]"
        # Keep a prefix of complete candidate records and leave room for the marker.
        remaining = observation_budget - tokens.estimate(header) - tokens.estimate(marker)
        if remaining < 0:
            text = tokens.truncate_to(header, observation_budget, marker=marker)
        else:
            kept = []
            for row in rows:
                remaining -= tokens.estimate(row)
                if remaining < 0:
                    break
                kept.append(row)
            text = header + "".join(kept) + marker
    return SweepResult(text, batches)
