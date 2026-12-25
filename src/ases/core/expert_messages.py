"""Load source, attest coverage and follow one round of v2 expert requests."""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ases import tokens
from ases.core.context_sources import log_address, region_source_address, source_addresses
from ases.core.handoff import Address as LogAddress, HandoffRecorder
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.core.trace import TraceRecorder, prompt_budget
from ases.gateway.output import call_scope
from ases.gateway.client import ReasoningOverflow, BudgetExhausted, ContextOverflow, LLMClient, LLMError
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.logs import LogRange
from ases.knowledge.resolve import page_source
from ases.knowledge.spans import SourceReader, SourceSpan, covers, merge_spans

if TYPE_CHECKING:
    from ases.core.orchestrator import Index
    from ases.index.partition import Region

SYSTEM = """You are a read-only region expert. Use the supplied primary source as evidence.
Distinguish no findings from files not shown. Neighbour signatures and headings are leads.
Reply with one JSON object in this form:
{"src":"expert","dst":"orchestrator","kind":"finding","claims":[{"id":"c1","text":"what you found",
"addresses":["pkg/file.py:L10-14"],"confidence":"high","basis":"read","item":"pkg.file.func",
"polarity":"positive"}],"coverage":{"seen":[],"unseen":[]},"requests":[]}
Kinds: finding, answer, request, refute. Confidence: high, medium, low. Basis: read or inferred.
Use read only for claims supported by the supplied original source. The harness fills coverage.
Addresses use path, path:L10-14, sym:pkg.file.func, path#heading/sub-heading or key:path#a.b.
For list questions, name each item in its own claim. Positive includes the item in the requested
list, negative excludes it. Omit item and polarity for other claims. Use an empty claims list
when you have no findings. Put exact addresses you still need in requests."""

STRUCTURED_ADDRESSES = (
    "\nInterfaces use api:path#GET /route, api:path#schema/Name, or api:path#Service.Method. "
    "Database definitions use table:path#schema.table or table:path#schema.table.column. "
    "Logs use log:path#summary, log:path#template/1, or log:path#L120-L180."
)


def _combine(first: list[Claim], second: list[Claim]) -> list[Claim]:
    claims = first.copy()
    for claim in second:
        for i, prior in enumerate(claims):
            if replace(claim, id=prior.id, basis=prior.basis) == prior:
                if claim.basis == "read":
                    claims[i] = replace(claim, id=prior.id)
                break
        else:
            ids = {prior.id for prior in claims}
            while claim.id in ids:
                claim = replace(claim, id=f"hop-{claim.id}")
            claims.append(claim)
    return claims


def expert_system(idx: Index, for_sweep: bool) -> str:
    system = SYSTEM + ("\nThis is a sweep. Report each concrete finding separately." if for_sweep else "")
    view = idx.knowledge
    if view is not None and view.graph.kinds:
        system += STRUCTURED_ADDRESSES
    if idx.graph.java_packages:
        system = system.replace("pkg/file.py", "pkg/Type.java").replace("pkg.file.func", "pkg.Type.method")
    return system


def ask(idx: Index, workdir: Path, region: Region, question: str, *, llm: LLMClient, run_id: str,
        window: int, output: int, request_limit: int, for_sweep: bool, recorder: HandoffRecorder | None,
        step: int, trace: TraceRecorder | None = None) -> ContextMessage:
    system = expert_system(idx, for_sweep)
    view = idx.knowledge
    room = window - output - 300 - tokens.estimate(system)
    question_text = f"\n\n# Question\n{question}"
    remaining = room - tokens.estimate(question_text)
    if remaining < 0:
        raise ContextOverflow("question too large for the window")
    reader = SourceReader(workdir, idx.graph, omit=view.omit if view is not None else (),
                          large_python=view is None, strict_lines=True, extended=view is not None)
    region_addresses = [str(region_source_address(path, extended=view is not None)) for path in region.files]
    loaded: dict[str, tuple[LogAddress, ...]] = {}
    coverage: dict[str, tuple[Span, ...]] = defaultdict(tuple)
    delivered: dict[str, None] = {}
    parts: list[str] = []
    src, dst = f"expert:{region.id}", "sweep" if for_sweep else "orchestrator"
    expert_run = f"{run_id}.expert"

    def load(value: str) -> bool:
        nonlocal remaining
        try:
            address = Address.parse(value)
            source = reader.read(address)
            shown = [value]
            if isinstance(source, LogRange):
                page = page_source(source, f"### {value}\n", 1, remaining - 1)
                if not page.rows:
                    return False
                block = page.text + "\n\n"
                spans = merge_spans(span for _, span in page.rows)
                locations = tuple(LogAddress(source.name, line, line) for line, _ in page.log_lines)
                if page.more or not reader.covered(address, spans):
                    shown = [str(Address("log", source.name, start=line, end=line)) for line, _ in page.log_lines]
            else:
                spans = source.spans
                block = f"### {value}\n{source.file.numbered(spans)}\n\n"
                locations = source_addresses(source.file, spans) if recorder is not None else ()
        except ValueError:
            return False
        key = reader.coverage_key(address)
        if covers(coverage[key], spans):
            return False
        cost = tokens.estimate(block)
        if cost > remaining:
            return False
        remaining -= cost
        parts.append(block)
        loaded[value] = locations
        coverage[key] = merge_spans((*coverage[key], *spans))
        delivered.update(dict.fromkeys(shown))
        return True

    def seen(value: str) -> bool:
        address = Address.parse(value)
        return reader.covered(address, coverage.get(reader.coverage_key(address), ()))

    def invoke(new: list[str], suffix: str = "", round_num: int = 1) -> ContextMessage:
        unseen = [value for value in region_addresses if not seen(value)]
        user = "".join(parts) + question_text + suffix
        if unseen:
            user += tokens.truncate_to(f"\n\nFiles not shown in full: {', '.join(unseen)}", room - tokens.estimate(user))
        lane = trace.lane(f"expert:{region.id}") if trace is not None else 1
        t_compose = trace.now() if trace is not None else 0
        if trace is not None:
            trace.record("expert_compose", "expert", dur_us=trace.now() - t_compose, args={
                "region": region.id, "loaded_addresses": list(delivered.keys()),
                "unseen": unseen, "total_tokens": tokens.estimate(system) + tokens.estimate(user),
                "round": round_num},
                agent=f"expert:{region.id}", tid=lane)
        started = time.time() if recorder is not None else None
        prompt_tokens = tokens.estimate(system) + tokens.estimate(user)
        budget = prompt_budget(prompt_tokens, window, output)
        expert_input = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if not budget["ok"]:
            if trace is not None:
                trace.record("expert_llm_call", "llm", dur_us=0, args={
                    "run_id": expert_run, "region": region.id, "round": round_num,
                    "input": expert_input, "output": "", "error": "preflight_overflow", **budget},
                    agent=f"expert:{region.id}", trigger=f"round_{round_num}", tid=lane)
            raise ContextOverflow("predicted context overflow")
        t_llm = trace.now() if trace is not None else 0
        try:
            with call_scope(src) as request_id:
                reply = llm.chat(expert_input, run_id=expert_run, window=window, max_tokens=output, json_mode=True)
        except (ContextOverflow, BudgetExhausted, LLMError, OSError, RecursionError) as exc:
            if trace is not None:
                trace.record("expert_llm_call", "llm", dur_us=trace.now() - t_llm, args={
                    "run_id": expert_run, "request_id": request_id, "region": region.id, "round": round_num,
                    "input": expert_input, "output": "", "error": ("reasoning_overflow" if isinstance(exc, ReasoningOverflow) else type(exc).__name__), **budget},
                    agent=f"expert:{region.id}", trigger=f"round_{round_num}", tid=lane)
            raise
        if trace is not None:
            usage = getattr(reply, "usage", {}) or {}
            trace.record("expert_llm_call", "llm", dur_us=trace.now() - t_llm, args={
                "run_id": expert_run, "request_id": request_id,
                "region": region.id,
                "prompt_tokens": usage.get("prompt_tokens", prompt_tokens),
                "completion_tokens": usage.get("completion_tokens", tokens.estimate(reply.text)),
                "round": round_num,
                "input": expert_input,
                "output": reply.text,
                "window": budget["window"], "max_tokens": budget["max_tokens"],
                "reasoning_reserve": budget["reasoning_reserve"]},
                agent=f"expert:{region.id}", trigger=f"round_{round_num}", tid=lane)
        if recorder is not None:
            addresses = []
            for value in new:
                addresses.extend(loaded[value])
            recorder.record("load", step=step, ts=started, src="repository", dst=src,
                            call_run_id=expert_run, addresses=addresses, unseen=map(log_address, unseen))
        message = ContextMessage.from_model(reply.text, src=src, dst=dst, coverage=Coverage(list(delivered), unseen))
        return replace(message, claims=[claim if claim.addresses and all(map(seen, claim.addresses))
                                        else replace(claim, basis="inferred") for claim in message.claims])

    for value in region_addresses:
        load(value)
    if view is not None and (halo := view.halos.get(region.id)):
        for line in halo.splitlines():
            row = line + "\n"
            cost = tokens.estimate(row)
            if cost > remaining:
                break
            parts.append(row)
            remaining -= cost
    first = invoke(list(loaded), round_num=1)
    pending = [value for value in dict.fromkeys(first.requests) if not seen(value)]
    first = replace(first, requests=pending)
    if not pending or request_limit <= 0:
        return first

    suffix = "\n\nThe requested source is included above. Answer the original question again."
    remaining -= tokens.estimate(suffix)
    added = []
    for value in pending:
        if len(added) >= request_limit or remaining <= 0:
            break
        if load(value):
            added.append(value)
    if not added:
        return first
    if recorder is not None:
        recorder.record("query", step=step, src=src, dst="repository", call_run_id=expert_run,
                        addresses=map(log_address, added))
    try:
        second = invoke(added, suffix, round_num=2)
    except (BudgetExhausted, ContextOverflow, LLMError):
        return first
    requests = [value for value in dict.fromkeys([*pending, *second.requests]) if not seen(value)]
    return replace(second, claims=_combine(first.claims, second.claims), requests=requests)
