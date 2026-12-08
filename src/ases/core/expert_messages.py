"""Load source, attest coverage and follow one round of v2 expert requests."""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ases import tokens
from ases.core.context_sources import log_address, log_spans
from ases.core.handoff import HandoffRecorder
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMClient, LLMError
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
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
    if idx.graph.java_packages:
        system = system.replace("pkg/file.py", "pkg/Type.java").replace("pkg.file.func", "pkg.Type.method")
    return system


def ask(idx: Index, workdir: Path, region: Region, question: str, *, llm: LLMClient, run_id: str,
        window: int, output: int, request_limit: int, for_sweep: bool, recorder: HandoffRecorder | None,
        step: int) -> ContextMessage:
    system = expert_system(idx, for_sweep)
    room = window - output - 300 - tokens.estimate(system)
    question_text = f"\n\n# Question\n{question}"
    remaining = room - tokens.estimate(question_text)
    if remaining < 0:
        raise ContextOverflow("question too large for the window")
    view = idx.knowledge
    reader = SourceReader(workdir, idx.graph, omit=view.omit if view is not None else (),
                          large_python=view is None, strict_lines=True)
    region_addresses = [str(Address("file", path)) for path in region.files]
    loaded: dict[str, SourceSpan] = {}
    coverage: dict[str, tuple[Span, ...]] = defaultdict(tuple)
    parts: list[str] = []
    src, dst = f"expert:{region.id}", "sweep" if for_sweep else "orchestrator"
    expert_run = f"{run_id}.expert"

    def load(value: str) -> bool:
        nonlocal remaining
        try:
            source = reader.read(Address.parse(value))
        except ValueError:
            return False
        path, spans = source.file.name, source.spans
        if covers(coverage[path], spans):
            return False
        block = f"### {value}\n{source.file.numbered(spans)}\n\n"
        cost = tokens.estimate(block)
        if cost > remaining:
            return False
        remaining -= cost
        parts.append(block)
        loaded[value] = source
        coverage[path] = merge_spans((*coverage[path], *spans))
        return True

    def seen(value: str) -> bool:
        address = Address.parse(value)
        if not (prior := coverage.get(reader.path(address))):
            return False
        try:
            return covers(prior, reader.read(address).spans)
        except ValueError:
            return False

    def invoke(new: list[str], suffix: str = "") -> ContextMessage:
        unseen = [value for value in region_addresses if not seen(value)]
        user = "".join(parts) + question_text + suffix
        if unseen:
            user += tokens.truncate_to(f"\n\nFiles not shown in full: {', '.join(unseen)}", room - tokens.estimate(user))
        started = time.time() if recorder is not None else None
        reply = llm.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                         run_id=expert_run, window=window, max_tokens=output, json_mode=True)
        if recorder is not None:
            addresses = []
            for value in new:
                source = loaded[value]
                addresses.extend(log_spans(source.file.name, source.file.offsets, source.spans))
            recorder.record("load", step=step, ts=started, src="repository", dst=src,
                            call_run_id=expert_run, addresses=addresses, unseen=map(log_address, unseen))
        message = ContextMessage.from_model(reply.text, src=src, dst=dst, coverage=Coverage(list(loaded), unseen))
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
    first = invoke(list(loaded))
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
        second = invoke(added, suffix)
    except (BudgetExhausted, ContextOverflow, LLMError):
        return first
    requests = [value for value in dict.fromkeys([*pending, *second.requests]) if not seen(value)]
    return replace(second, claims=_combine(first.claims, second.claims), requests=requests)
