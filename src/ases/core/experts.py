"""Region experts: a read-only helper that holds one whole region in context and answers a question.

The orchestrator uses experts when it does not know *where* something is, or wants a region-level
explanation. Experts must cite file:line evidence; the orchestrator is instructed to verify
critical facts with `read_symbol` (experts contribute analysis, never writes).
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal, overload

from ases import tokens
from ases.config import Budget
from ases.core import expert_messages
from ases.core.call_budget import CallBudget, account
from ases.core.context_sources import region_source_address, source_addresses
from ases.core.handoff import Address, Claim, HandoffRecorder
from ases.core.handoff_context import evidence_addresses, expert_answer_claims, text_claims
from ases.core.messages import ContextMessage, Coverage, ProtocolVersion
from ases.core.recursive_expert import SplitExpert
from ases.core.source_blocks import Block, Sources
from ases.core.trace import TraceRecorder, prompt_budget
from ases.gateway.output import call_scope
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMClient, LLMError, ReasoningOverflow
from ases.java_source import read_java
from ases.knowledge.sources import read_index_source, source_path
from ases.knowledge.spans import SourceReader, SourceSpan

if TYPE_CHECKING:  # pragma: no cover
    from ases.core.orchestrator import Index
    from ases.index.partition import Region

EXPERT_OUTPUT = 1200

SYSTEM = """You are a region expert in a code-analysis system. You are given the source of one
region (a few files) of a larger Python repository, and one question. If some files of the region
did not fit, they are listed at the end; never guess their contents. Answer only from the source shown. Cite evidence as file:line. If the answer depends on code outside your region, say exactly
which symbol (module.function) must be read next.
Reply with one JSON object: {"answer": "...", "evidence": ["file:line", ...],
"outside_dependencies": ["pkg.module.func", ...]}"""

SWEEP_SYSTEM = SYSTEM + """
For a sweep, include "candidates": [{"candidate": "pkg.module.name", "evidence": ["file:line", ...]}].
List each finding separately. Start each evidence string with file:line, then quote the short
excerpt that shows the deviation or the expected behavior from a docstring or sibling helper.
If you have no findings, use "answer": "no findings" and empty evidence and candidates lists."""


@dataclass(frozen=True)
class RegionAnswer:
    data: dict
    error: str = ""
    message: ContextMessage | None = None


def _numbered(path: Path, rel: str) -> str:
    lines = (StringIO(read_java(path)) if path.suffix == ".java"
             else path.read_text(encoding="utf-8", errors="replace").splitlines())
    return f"### {rel}\n" + "\n".join(f"{i:4d}| " + line.removesuffix("\n") for i, line in enumerate(lines, 1))


def _claims(data: dict) -> tuple[Claim, ...]:
    evidence = evidence_addresses(data.get("evidence"))
    candidates = data.get("candidates")
    structured = []
    if isinstance(candidates, list):
        for candidate in candidates:
            if isinstance(candidate, dict) and isinstance(name := candidate.get("candidate"), str) and name.strip():
                structured.append(Claim(name.strip(), evidence_addresses(candidate.get("evidence")) or evidence,
                                        "candidate"))
    answer = expert_answer_claims(str(data.get("answer", "")), evidence)
    dependencies = data.get("outside_dependencies")
    mentions = ([Claim(name, verdict="dependency") for name in dependencies if isinstance(name, str)]
                if isinstance(dependencies, list) else [])
    return (*structured, *answer, *mentions)


def _numbered_source(root: Path, rel: str, omit: tuple[Path, ...]) -> str | None:
    path = source_path(root, rel, omit=omit)
    if path is None or (source := read_index_source(path)) is None:
        return None
    lines = StringIO(source) if path.suffix == ".java" else source.splitlines()
    return f"### {rel}\n" + "\n".join(f"{i:4d}| " + line.removesuffix("\n") for i, line in enumerate(lines, 1))


def _legacy_system(idx: Index, for_sweep: bool) -> str:
    system = SWEEP_SYSTEM if for_sweep else SYSTEM
    if idx.knowledge is not None:
        system = system.replace("larger Python repository", "larger repository of code, documents and configuration")
        system = system.replace("file:line", "path:Lstart-end")
        system += "\nNeighbour context contains signatures and headings. Use addresses to request the source."
        if idx.knowledge.graph.kinds:
            system += expert_messages.STRUCTURED_ADDRESSES
    if idx.graph.java_packages:
        system = (system.replace("larger Python repository", "larger repository with Java source")
                  .replace("module.function", "pkg.Type.method").replace("pkg.module.func", "pkg.Type.method")
                  .replace("pkg.module.name", "pkg.Type.member").replace("docstring", "Javadoc comment"))
    return system


def plan_split(idx: Index, workdir: Path, region: Region, question: str, *, run_id: str, window: int,
               protocol: ProtocolVersion, for_sweep: bool, recorder: HandoffRecorder | None,
               step: int) -> SplitExpert | None:
    view = idx.knowledge
    reader = SourceReader(workdir, idx.graph, omit=view.omit if view else (), large_python=view is None,
                          strict_lines=True, extended=view is not None)
    sources = Sources.read(reader, (str(region_source_address(path, extended=view is not None)) for path in region.files))
    blocks = sources.blocks
    if protocol == "v2":
        system = expert_messages.expert_system(idx, for_sweep)
        room = window - EXPERT_OUTPUT - 300 - tokens.estimate(system) - tokens.estimate(f"\n\n# Question\n{question}")
        used = sum(block.cost for block in blocks)
    else:
        room = window - EXPERT_OUTPUT - 300 - tokens.estimate(_legacy_system(idx, for_sweep)) - tokens.estimate(question)
        used = 0
        for block in blocks:
            assert isinstance(block.source, SourceSpan)
            text = block.text
            if not block.source.file.virtual:
                text = text.replace(f"### {block.address}\n", f"### {block.source.file.name}\n", 1)
            used += tokens.estimate(text if for_sweep or view else text.removesuffix("\n\n"))
    if not blocks or used <= room:
        return None
    system = expert_messages.expert_system(idx, for_sweep) + (
        "\nThis is one sub-block of a region. Report only findings from this sub-block. "
        "Use an empty claims list when there are no findings.")
    return SplitExpert(reader, sources, region.id, question, system, window, min(EXPERT_OUTPUT, max(1, window // 5)),
                       for_sweep, recorder, step, run_id)


def split_answer(message: ContextMessage, protocol: ProtocolVersion, *, for_sweep: bool,
                 verify: bool = True) -> RegionAnswer | str:
    if protocol == "v2":
        return RegionAnswer({}, message=message)
    claims = [claim for claim in message.claims if claim.polarity != "negative"]
    answer = "\n".join(dict.fromkeys(claim.text for claim in claims)) or "no findings"
    evidence = list(dict.fromkeys(value for claim in claims for value in claim.addresses))
    gaps = ", ".join(f"{value} ({message.coverage.reasons[value]})" for value in message.coverage.unseen)
    if for_sweep:
        return RegionAnswer({"answer": answer, "evidence": evidence,
                             "candidates": [{"candidate": claim.item, "evidence": claim.addresses}
                                            for claim in claims if claim.item]}, gaps, message)
    notes = [f"Expert {message.src.removeprefix('expert:')} answer: {answer}",
             f"Evidence: {', '.join(evidence) or '(none — treat as unverified)'}",
             f"Outside dependencies: {', '.join(message.requests) or '(none)'}"]
    if gaps:
        notes.append(f"Source the expert could not see: {gaps}")
    if verify:
        notes.append("(Verify critical facts with read_symbol or read.)")
    return "\n".join(notes)


def unread_region(idx: Index, region: Region, reason: str, *, for_sweep: bool) -> ContextMessage:
    gaps = {str(region_source_address(path, extended=idx.knowledge is not None)): reason for path in region.files}
    return ContextMessage(f"expert:{region.id}", "sweep" if for_sweep else "orchestrator", "finding",
                          coverage=Coverage([], list(gaps), gaps))


@overload
def ask_region(idx: "Index", workdir: Path, region_id: str, question: str, *, llm: LLMClient,
               run_id: str, window: int, for_sweep: Literal[False] = False,
               recorder: HandoffRecorder | None = None, step: int = 0,
               protocol: Literal["v1"] = "v1", verify: bool = True, recursive: bool = False,
               on_split: Callable[[], None] | None = None, trace: TraceRecorder | None = None) -> str: ...


@overload
def ask_region(idx: "Index", workdir: Path, region_id: str, question: str, *, llm: LLMClient,
               run_id: str, window: int, for_sweep: Literal[True],
               recorder: HandoffRecorder | None = None, step: int = 0,
               protocol: Literal["v1"] = "v1", recursive: bool = False,
               on_split: Callable[[], None] | None = None, trace: TraceRecorder | None = None) -> RegionAnswer: ...


@overload
def ask_region(idx: "Index", workdir: Path, region_id: str, question: str, *, llm: LLMClient,
               run_id: str, window: int, for_sweep: bool = False, recorder: HandoffRecorder | None = None,
               step: int = 0, protocol: Literal["v2"], request_limit: int = 3,
               recursive: bool = False, verify: bool = True, on_split: Callable[[], None] | None = None,
               trace: TraceRecorder | None = None) -> RegionAnswer: ...


def ask_region(idx: "Index", workdir: Path, region_id: str, question: str, *, llm: LLMClient,
               run_id: str, window: int, for_sweep: bool = False,
               recorder: HandoffRecorder | None = None, step: int = 0,
               protocol: ProtocolVersion = "v1", request_limit: int = 3, verify: bool = True,
               recursive: bool = False, on_split: Callable[[], None] | None = None,
               trace: TraceRecorder | None = None) -> str | RegionAnswer:
    region = next((r for r in idx.regions if r.id == region_id), None)
    if region is None:
        known = ", ".join(r.id for r in idx.regions)
        failure = f"Unknown region {region_id!r}. Known regions: {known}"
        return RegionAnswer({}, failure) if for_sweep or protocol == "v2" else failure
    if recursive and (plan := plan_split(idx, workdir, region, question, run_id=run_id, window=window,
                                        protocol=protocol, for_sweep=for_sweep, recorder=recorder, step=step)):
        from ases.core.sweep import expert_concurrency

        calls = account(llm, Budget().c_task_caps(len(idx.regions))[0])
        message = plan.ask(calls, expert_concurrency(), reserve=int(isinstance(llm, CallBudget)), on_split=on_split)
        return split_answer(message, protocol, for_sweep=for_sweep, verify=verify)
    if protocol == "v2":
        try:
            message = expert_messages.ask(idx, workdir, region, question, llm=llm, run_id=run_id,
                                          window=window, output=EXPERT_OUTPUT, request_limit=request_limit,
                                          for_sweep=for_sweep, recorder=recorder, step=step, trace=trace)
        except ReasoningOverflow:
            return RegionAnswer({}, "reasoning_overflow")
        except ContextOverflow as exc:
            return RegionAnswer({}, str(exc) or "region too large for the window")
        except BudgetExhausted:
            if not isinstance(llm, CallBudget) or not llm.split:
                raise
            message = unread_region(idx, region, "call cap or gateway budget reached", for_sweep=for_sweep)
            return RegionAnswer({}, message=message)
        return RegionAnswer({}, message=message)
    system = _legacy_system(idx, for_sweep)
    view = idx.knowledge
    if view is not None:
        workdir = workdir.resolve()
    budget = window - EXPERT_OUTPUT - tokens.estimate(system) - tokens.estimate(question) - 300
    if budget < 0:
        failure = "question too large for the window"
        return RegionAnswer({}, failure) if for_sweep else f"Expert for {region_id} failed: {failure}."
    parts, used, skipped = [], 0, []
    shown = []
    halo = view.halos.get(region_id, "") if view is not None else ""
    reader = SourceReader(workdir, idx.graph, omit=view.omit) if view is not None else None
    for rel in region.files:
        summary = None
        address = region_source_address(rel, extended=reader is not None)
        if reader is not None and address.kind == "log":
            try:
                summary = reader.read(address)
            except ValueError:
                text = None
            else:
                assert isinstance(summary, SourceSpan)
                text = f"### {address}\n" + summary.file.numbered(summary.spans)
        else:
            text = _numbered(workdir / rel, rel) if view is None else _numbered_source(workdir, rel, view.omit)
        if text is None:
            skipped.append(rel)
            continue
        cost = tokens.estimate(f"{text}\n\n" if for_sweep or view is not None else text)
        if used + cost > budget:
            skipped.append(rel)
            continue
        parts.append(text)
        used += cost
        if recorder is not None:
            if summary is not None:
                shown.extend(source_addresses(summary.file, summary.spans))
            else:
                shown.append(Address(rel, 1, text.count("\n")) if text.partition("\n")[2] else Address(rel))
    if halo:
        heading, _, signatures = halo.partition("\n")
        room = budget - used - tokens.estimate(heading + "\n\n\n")
        rows = []
        for row in signatures.splitlines():
            room -= tokens.estimate(row + "\n")
            if room < 0:
                break
            rows.append(row)
        if rows:
            parts.append("\n".join([heading, *rows]))
    user = "\n\n".join(parts) + f"\n\n# Question\n{question}"
    if skipped:
        label = "Files not shown due to size" if view is None else "Files not shown"
        suffix = f"\n\n({label}: {', '.join(skipped)})"
        remaining = window - EXPERT_OUTPUT - tokens.estimate(system) - tokens.estimate(user)
        if for_sweep:
            remaining -= 300
        user += tokens.truncate_to(suffix, remaining)
    context = f"expert:{region_id}"
    call_run_id = f"{run_id}.expert"
    started = time.time() if recorder is not None else None
    role = "sweep" if for_sweep else "ask_region"
    lane = trace.lane(f"expert:{region_id}") if trace is not None else 1
    t_compose = trace.now() if trace is not None else 0
    expert_system = system
    expert_user = user
    if trace is not None:
        trace.record("expert_compose", "expert", dur_us=trace.now() - t_compose, args={
            "region": region_id, "loaded_addresses": [str(a) for a in shown],
            "unseen": skipped, "total_tokens": tokens.estimate(system) + tokens.estimate(user),
            "segments": [{"kind": "system", "tokens": tokens.estimate(system)},
                         {"kind": "source", "tokens": used},
                         {"kind": "question", "tokens": tokens.estimate(question)}]},
            agent=context, tid=lane)
    prompt_tokens = tokens.estimate(system) + tokens.estimate(user)
    budget = prompt_budget(prompt_tokens, window, EXPERT_OUTPUT)
    expert_input = [{"role": "system", "content": expert_system},
                    {"role": "user", "content": expert_user}]
    if not budget["ok"]:
        if trace is not None:
            trace.record("expert_llm_call", "llm", dur_us=0, args={
                "run_id": call_run_id, "region": region_id, "round": 1,
                "input": expert_input, "output": "", "error": "preflight_overflow", **budget},
                agent=context, trigger=role, tid=lane)
        failure = "predicted context overflow"
        return RegionAnswer({}, failure) if for_sweep else f"Expert for {region_id} failed: {failure}."
    t_llm = trace.now() if trace is not None else 0
    try:
        with call_scope(context) as request_id:
            res = llm.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                           run_id=call_run_id, window=window, max_tokens=EXPERT_OUTPUT,
                           json_mode=True)
    except (LLMError, OSError, RecursionError) as exc:
        reason = "reasoning_overflow" if isinstance(exc, ReasoningOverflow) else type(exc).__name__
        if trace is not None:
            trace.record("expert_llm_call", "llm", dur_us=trace.now() - t_llm, args={
                "run_id": call_run_id, "request_id": request_id, "region": region_id, "round": 1,
                "input": expert_input, "output": "", "error": reason, **budget},
                agent=context, trigger=role, tid=lane)
        if not isinstance(exc, ReasoningOverflow):
            raise
        return RegionAnswer({}, reason) if for_sweep else f"Expert for {region_id} failed: {reason}."
    except ContextOverflow:
        if trace is not None:
            trace.record("expert_llm_call", "llm", dur_us=trace.now() - t_llm, args={
                "run_id": call_run_id, "request_id": request_id, "region": region_id, "round": 1, "input": expert_input,
                "output": "", "error": "context_overflow", **budget},
                agent=context, trigger=role, tid=lane)
        failure = "region too large for the window"
        return RegionAnswer({}, failure) if for_sweep else f"Expert for {region_id} failed: {failure}."
    except BudgetExhausted:
        if trace is not None:
            trace.record("expert_llm_call", "llm", dur_us=trace.now() - t_llm, args={
                "run_id": call_run_id, "request_id": request_id, "region": region_id, "round": 1, "input": expert_input,
                "output": "", "error": "budget_exhausted", **budget},
                agent=context, trigger=role, tid=lane)
        if not isinstance(llm, CallBudget) or not llm.split:
            raise
        message = unread_region(idx, region, "call cap or gateway budget reached", for_sweep=for_sweep)
        return split_answer(message, protocol, for_sweep=for_sweep, verify=verify)
    if trace is not None:
        usage = getattr(res, "usage", {}) or {}
        trace.record("expert_llm_call", "llm", dur_us=trace.now() - t_llm, args={
            "run_id": call_run_id, "request_id": request_id,
            "region": region_id,
            "prompt_tokens": usage.get("prompt_tokens", prompt_tokens),
            "completion_tokens": usage.get("completion_tokens", tokens.estimate(res.text)),
            "round": 1,
            "input": expert_input,
            "output": res.text,
            "window": budget["window"], "max_tokens": budget["max_tokens"],
            "reasoning_reserve": budget["reasoning_reserve"]},
            agent=context, trigger=role, tid=lane)
    if recorder is not None:
        recorder.record("load", step=step, ts=started, src="repository", dst=context,
                        call_run_id=call_run_id, addresses=shown, unseen=map(Address, skipped))

    def record_claims(claims: tuple[Claim, ...]) -> None:
        if recorder is not None and claims:
            recorder.record("claim", step=step, src=context, dst="sweep" if for_sweep else "orchestrator",
                            call_run_id=call_run_id, claims=claims)

    try:
        data = json.loads(res.text)
        if recorder is not None and isinstance(data, dict):
            record_claims(_claims(data))
        if for_sweep:
            if not isinstance(data, dict):
                return RegionAnswer({}, "unstructured expert response")
            return RegionAnswer(data, f"{len(skipped)} files omitted for context" if skipped else "")
        ev = ", ".join(map(str, data.get("evidence", [])))
        dep = ", ".join(map(str, data.get("outside_dependencies", [])))
        unseen = f"\nFiles the expert could not see: {', '.join(skipped)}" if skipped else ""
        verification = "read_symbol" if view is None else "read"
        guidance = f"\n(Verify critical facts with {verification}.)" if verify else ""
        return (f"Expert {region_id} answer: {data.get('answer', '')}\nEvidence: {ev or '(none — treat as unverified)'}\n"
                f"Outside dependencies: {dep or '(none)'}{unseen}{guidance}")
    except (json.JSONDecodeError, AttributeError):
        if recorder is not None:
            record_claims(text_claims(res.text))
        if for_sweep:
            return RegionAnswer({}, "unstructured expert response")
        return f"Expert {region_id} (unstructured): {tokens.truncate_to(res.text, 800)}"
