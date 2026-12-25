"""Query a region directory in parallel and combine the experts' findings."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ases import tokens
from ases.config import Budget
from ases.core.call_budget import CallBudget, account
from ases.core.experts import RegionAnswer, ask_region, plan_split, split_answer, unread_region
from ases.core.handoff import Claim, HandoffRecorder
from ases.core.handoff_context import evidence_addresses, sweep_claims
from ases.core.messages import ContextMessage, ProtocolVersion
from ases.gateway.output import call_scope
from ases.gateway.client import ReasoningOverflow, BudgetExhausted, ContextOverflow, LLMClient, LLMError

if TYPE_CHECKING:
    from ases.core.orchestrator import Index

LEAD_OUTPUT = 1200
MAX_LEAD_DEPTH = 4
LEAD_SYSTEM = """Triage the supplied sweep candidates. Keep a candidate only if its evidence shows a concrete
deviation, such as a line that behaves differently from its docstring or sibling helpers.
Drop duplicates, vague findings, and findings without evidence. Use only exact names from the batch.
Return one JSON object with this shape.
{"keep": ["exact candidate name"], "drop": [{"candidate": "exact candidate name", "reason": "..."}]}
Give a reason of at most 12 words for each drop."""
_NO_FINDINGS = re.compile(
    r"(?:none|no (?:findings|candidates|violations|anomalies|issues|matches)(?: found)?"
    r"(?: here| (?:in|within|from) (?:this|the) region(?: r\d+)?)?)[.!]?", re.IGNORECASE,
)


@dataclass(frozen=True)
class Candidate:
    candidate: str
    evidence: tuple[str, ...]
    regions: tuple[str, ...]
    rule_ids: tuple[str, ...] = ()
    details: tuple[str, ...] = ()


@dataclass(frozen=True)
class SweepResult:
    text: str
    batches: int
    messages: tuple[ContextMessage, ...] = ()


@dataclass(frozen=True)
class _LeadDecision:
    dropped: set[str] = field(default_factory=set)
    invented: int = 0
    error: str = ""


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


def merge_candidates(candidates: list[Candidate]) -> dict[str, Candidate]:
    merged: dict[str, Candidate] = {}
    for candidate in candidates:
        name = candidate.candidate
        if name in merged:
            prior = merged[name]
            candidate = Candidate(name, tuple(dict.fromkeys(prior.evidence + candidate.evidence)),
                                  tuple(dict.fromkeys(prior.regions + candidate.regions)),
                                  tuple(dict.fromkeys(prior.rule_ids + candidate.rule_ids)),
                                  tuple(dict.fromkeys(prior.details + candidate.details)))
        else:
            candidate = Candidate(name, tuple(dict.fromkeys(candidate.evidence)), candidate.regions,
                                  candidate.rule_ids, candidate.details)
        merged[name] = candidate
    return merged


def lead_batches(candidates: list[Candidate], window: int, *, system: str = LEAD_SYSTEM,
                 output: int = LEAD_OUTPUT) -> Iterator[tuple[list[Candidate], str | None]]:
    """Pack in input order. An oversized record travels unchanged through the reduction."""
    budget = window - output - tokens.estimate(system) - 300 - tokens.estimate("[]")
    batch, rows, used = [], [], 0
    for candidate in candidates:
        data = {key: value for key, value in asdict(candidate).items()
                if value or key not in {"rule_ids", "details"}}
        row = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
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


def reduce_candidates(batch: list[Candidate], payload: str, llm: LLMClient, run_id: str,
                      window: int, recorder: HandoffRecorder | None = None, step: int = 0, *,
                      system: str = LEAD_SYSTEM, output: int = LEAD_OUTPUT, call_run_id: str | None = None,
                      stop_on_budget: bool = False, trace: object | None = None) -> _LeadDecision:
    lead_run = call_run_id or f"{run_id}.lead"
    started = trace.now() if trace is not None else 0

    def _emit(reply_text: str, error: str | None, kept: int, dropped: set[str], invented: int) -> None:
        if trace is None:
            return
        args = {"run_id": lead_run, "request_id": request_id, "kept": kept, "dropped": sorted(dropped), "invented": invented,
                "input": [{"role": "system", "content": system}, {"role": "user", "content": payload}],
                "output": reply_text}
        if error:
            args["error"] = error
        trace.record("lead_triage", "lead", dur_us=trace.now() - started, args=args,
                     agent="lead", trigger="sweep")

    try:
        with call_scope("lead") as request_id:
            reply = llm.chat([{"role": "system", "content": system},
                              {"role": "user", "content": payload}],
                             run_id=lead_run, window=window, max_tokens=output, json_mode=True)
        data = json.loads(reply.text)
    except ContextOverflow:
        _emit("", "context overflow", 0, set(), 0)
        return _LeadDecision(error="context overflow")
    except (BudgetExhausted, LLMError, OSError, ValueError, RecursionError) as exc:
        if stop_on_budget and isinstance(exc, BudgetExhausted):
            raise
        _emit("", "reasoning_overflow" if isinstance(exc, ReasoningOverflow) else type(exc).__name__, 0, set(), 0)
        return _LeadDecision(error=type(exc).__name__)
    keep = data.get("keep") if isinstance(data, dict) else None
    drop = data.get("drop") if isinstance(data, dict) else None
    if not isinstance(keep, list) or not isinstance(drop, list):
        _emit(reply.text, "unstructured lead response", 0, set(), 0)
        return _LeadDecision(error="unstructured lead response")

    expected = {candidate.candidate for candidate in batch}
    keep_names = [name for name in keep if isinstance(name, str)]
    drop_names = [name for record in drop
                  if isinstance(record, dict) and isinstance(name := record.get("candidate"), str)]
    invented = [name for name in keep_names + drop_names if name not in expected]
    # Explicit drops are the only way to remove a candidate. Keep wins if both lists name it.
    dropped = expected.intersection(drop_names).difference(keep_names)
    _emit(reply.text, None, len(keep_names), dropped, len(invented))
    if recorder is not None and (dropped or invented):
        claims = [Claim(candidate.candidate, evidence_addresses(candidate.evidence), "dropped")
                  for candidate in batch if candidate.candidate in dropped]
        claims.extend(Claim(name, verdict="invented") for name in invented)
        recorder.record("claim", step=step, src="lead", dst="sweep", call_run_id=lead_run, claims=claims)
    return _LeadDecision(dropped, len(invented))


def _candidate_rows(candidates: list[Candidate], evidence_limit: int | None) -> list[str]:
    return [f"\n- {c.candidate} ({', '.join(c.regions)}) — "
            f"{', '.join(c.evidence[:evidence_limit]) or '(no evidence)'}" for c in candidates]


def _dropped_line(dropped: list[str], count: int) -> str:
    if not dropped:
        return ""
    shown = dropped[:count]
    if count < len(dropped):
        shown.append(f"… and {len(dropped) - count} more")
    return f"\nDropped by lead ({len(dropped)}): {', '.join(shown)}"


def _with_dropped(text: str, dropped: list[str], budget: int) -> str:
    """Append complete names that fit, or the shortest summary if none fits the budget."""
    full = text + _dropped_line(dropped, len(dropped))
    if not dropped or tokens.estimate(full) <= budget:
        return full
    brief = text + _dropped_line(dropped, 0)
    if tokens.estimate(brief) > budget:
        return min(brief, full, key=tokens.estimate)

    lo, hi = 0, len(dropped) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if tokens.estimate(text + _dropped_line(dropped, mid)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text + _dropped_line(dropped, lo)


def _truncate_observation(header: str, rows: list[str], dropped: list[str], budget: int,
                          *, invented: int) -> str:
    marker = "\n[...truncated: additional sweep results omitted]"
    footer = _with_dropped("", dropped, 0)
    remaining = budget - tokens.estimate(footer)
    if remaining < 0:
        return tokens.truncate_to(f"Dropped by lead ({len(dropped)}): …", budget, marker="")

    if tokens.estimate(header + marker) > remaining:
        if invented:
            # Keep the invented count visible when the region and failure lists are too long.
            header = header.partition("\nFailures:")[0]
            failure = f"\nFailures: invented: {invented}"
            marker = failure + marker if tokens.estimate(failure + marker) <= remaining else failure
        text = tokens.truncate_to(header + marker, remaining, marker=marker)
    else:
        kept = [header]
        remaining -= tokens.estimate(header + marker)
        for row in rows:
            remaining -= tokens.estimate(row)
            if remaining < 0:
                break
            kept.append(row)
        text = "".join(kept) + marker
    return _with_dropped(text, dropped, budget)


def expert_concurrency() -> int:
    try:
        concurrency = int(os.environ.get("ASES_SWEEP_CONCURRENCY", "2"))
    except ValueError as exc:
        raise ValueError("ASES_SWEEP_CONCURRENCY must be a positive integer") from exc
    if concurrency < 1:
        raise ValueError("ASES_SWEEP_CONCURRENCY must be a positive integer")
    return concurrency


def sweep(idx: Index, workdir: Path, question: str, *, llm: LLMClient, run_id: str,
          window: int, observation_budget: int, recorder: HandoffRecorder | None = None,
          step: int = 0, protocol: ProtocolVersion = "v1", recursive: bool = False,
          trace: "TraceRecorder | None" = None) -> SweepResult:
    concurrency = expert_concurrency()
    plans = {}
    if recursive:
        for region in idx.regions:
            plan = plan_split(idx, workdir, region, question, run_id=run_id, window=window, protocol=protocol,
                              for_sweep=True, recorder=recorder, step=step)
            if plan is not None:
                plans[region.id] = plan
    reserve = int(isinstance(llm, CallBudget))
    calls = account(llm, Budget().c_task_caps(len(idx.regions))[0]) if plans else (
        llm if isinstance(llm, CallBudget) and llm.split else None)
    client = calls if calls is not None else llm

    def ask(region: str, request_limit: int = 3) -> RegionAnswer:
        try:
            if protocol == "v2":
                return ask_region(idx, workdir, region, question, llm=client, run_id=run_id, window=window,
                                  for_sweep=True, recorder=recorder, step=step, protocol="v2", trace=trace,
                                  **({"request_limit": request_limit} if request_limit != 3 else {}))
            return ask_region(idx, workdir, region, question, llm=client, run_id=run_id,
                              window=window, for_sweep=True, recorder=recorder, step=step, trace=trace)
        except (BudgetExhausted, LLMError, OSError, RecursionError) as exc:
            return RegionAnswer({}, type(exc).__name__)

    regions = [r.id for r in idx.regions]
    directory = {region.id: region for region in idx.regions}

    def answers(pool: ThreadPoolExecutor) -> Iterator[RegionAnswer]:
        if calls is None:
            yield from pool.map(ask, regions)
            return
        calls.split = True
        # Allocate in region order and let each split use the same concurrency as the outer sweep.
        i = 0
        while i < len(regions):
            region = regions[i]
            if plan := plans.get(region):
                yield split_answer(plan.ask(calls, concurrency, reserve=reserve), protocol, for_sweep=True)
                i += 1
            elif available := calls.remaining(reserve):
                followup = protocol == "v2" and available >= 2
                width = min(concurrency, available // (2 if followup else 1))
                end = i + 1
                while end < min(i + width, len(regions)) and regions[end] not in plans:
                    end += 1
                yield from pool.map(lambda region: ask(region, 3 if followup else 0), regions[i:end])
                i = end
            else:
                message = unread_region(idx, directory[region], "call cap or gateway budget reached", for_sweep=True)
                yield split_answer(message, protocol, for_sweep=True)
                i += 1

    candidates = []
    failures = []
    empty = 0
    messages = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for region, answer in zip(regions, answers(pool), strict=True):
            if protocol == "v2":
                if answer.message is None:
                    failures.append(f"{region}: {answer.error}")
                    if calls is not None:
                        messages.append(unread_region(idx, directory[region], f"expert failed ({answer.error})",
                                                      for_sweep=True))
                else:
                    messages.append(answer.message)
                    gaps = answer.message.coverage.reasons
                    if gaps:
                        failures.append(f"{region}: {len(gaps)} unseen addresses, see board coverage")
                    empty += not answer.message.claims and not gaps
                continue
            if answer.message is not None:
                messages.append(answer.message)
            found, no_findings = _findings(region, answer.data)
            candidates.extend(found)
            empty += no_findings and not (answer.message and answer.error)
            if answer.error or (not found and not no_findings):
                failures.append(f"{region}: {answer.error or 'empty expert response'}")

    if protocol == "v2":
        total = sum(len(message.claims) for message in messages)
        text = (f"Regions asked: {len(regions)}. {total} claims on the board. "
                f"{empty} experts reported no findings in the source shown. "
                "Check board coverage and requests for gaps."
                f"\nFailures: {', '.join(failures) or 'none'}")
        return SweepResult(tokens.truncate_to(text, observation_budget), 0, tuple(messages))

    coverage = (f"Regions asked ({len(regions)}): {', '.join(regions)}\n"
                f"{empty} regions: no findings\n")
    batches = invented = 0
    dropped: list[str] = []

    def result(text: str) -> SweepResult:
        if recorder is not None:
            retained = sweep_claims(text)
            names = {claim.item for claim in retained}
            omitted = [Claim(candidate.candidate, evidence_addresses(candidate.evidence), "omitted")
                       for candidate in candidates if candidate.candidate not in names]
            recorder.record("claim", step=step, src="sweep", dst="orchestrator", claims=(*retained, *omitted))
        return SweepResult(text, batches, tuple(messages))

    for depth in range(MAX_LEAD_DEPTH + 1):
        candidates = list(merge_candidates(candidates).values())
        reported_failures = [f"invented: {invented}", *failures] if invented else failures
        header = f"{coverage}Failures: {', '.join(reported_failures) or 'none'}\nCandidates:"
        for evidence_limit in (None, 2):
            rows = _candidate_rows(candidates, evidence_limit)
            text = _with_dropped(header + "".join(rows), dropped, observation_budget)
            if tokens.estimate(text) <= observation_budget:
                return result(text)
        if depth == MAX_LEAD_DEPTH:
            break

        kept = []
        starting_batches = batches
        for batch, payload in lead_batches(candidates, window):
            if payload is None:
                kept.extend(batch)
                continue
            if calls is not None and not calls.remaining(reserve):
                kept.extend(batch)
                continue
            batches += 1
            decision = reduce_candidates(batch, payload, client, run_id, window, recorder, step, trace=trace)
            invented += decision.invented
            if decision.error:
                failures.append(f"lead level {depth + 1} batch {batches}: {decision.error}")
            for candidate in batch:
                if candidate.candidate in decision.dropped:
                    dropped.append(candidate.candidate)
                else:
                    kept.append(candidate)
        if batches == starting_batches:
            break
        candidates = kept

    text = _truncate_observation(header, rows, dropped, observation_budget, invented=invented)
    return result(text)
