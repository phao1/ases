"""Ask bounded sub-experts, then merge their addressed findings in source order."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from itertools import islice

from ases import tokens
from ases.core.call_budget import CallBudget
from ases.core.context_sources import log_address
from ases.core.handoff import Claim as LogClaim
from ases.core.handoff import HandoffRecorder
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.core.source_blocks import (
    MAX_DEPTH, MAX_FAN_OUT, Block, Branch, Sources, branches, chunks, loaded_spans, shown_addresses,
)
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMError
from ases.knowledge.address import Address
from ases.knowledge.spans import SourceReader, covers

_EMPTY = re.compile(r"(?:|none|nothing here|no (?:relevant )?(?:findings|matches|issues|violations)(?: found)?"
                    r"(?: here| in (?:this|the) (?:region|sub-block))?)[.!]?", re.IGNORECASE)
_MERGE = """Merge structured sub-expert answers to the same question. Only the supplied messages and any
cited primary source shown here are available. Preserve distinct findings, contrary claims, addresses, rule IDs
and outstanding requests. Synthesize a cross-block conclusion when the evidence supports it. Use empty claims
when there are no findings. Return the same JSON message schema as the inputs."""


def _unique(claims: list[Claim]) -> list[Claim]:
    unique = {replace(claim, id="claim").to_json(): claim for claim in claims}
    return [replace(claim, id=f"c{i}") for i, claim in enumerate(unique.values(), 1)]


def _serialize(message: ContextMessage) -> str:
    return json.dumps(asdict(message), ensure_ascii=False, separators=(",", ":")) + "\n"


def _merge_input(messages: list[ContextMessage], room: int) -> tuple[str, list[Claim]]:
    complete = "".join(map(_serialize, messages))
    if tokens.estimate(complete) <= room:
        return complete, [claim for message in messages for claim in message.claims]
    used, parts, claims, omitted = 20, [], [], 0
    for message in messages:
        for claim in message.claims:
            short = replace(claim, text=tokens.truncate_to(claim.text, 120))
            excerpt = replace(message, claims=[short], coverage=Coverage(message.coverage.seen[:1]), requests=[])
            row = _serialize(excerpt)
            cost = tokens.estimate(row)
            if used + cost <= room:
                used += cost
                parts.append(row)
                claims.append(claim)
            else:
                omitted += 1
    if parts and omitted:
        parts.append(f"Findings omitted from this prompt: {omitted}. The harness retains them.\n")
    return "".join(parts), claims


@dataclass(frozen=True, slots=True)
class SplitExpert:
    reader: SourceReader
    sources: Sources
    region: str
    question: str
    system: str
    window: int
    output: int
    for_sweep: bool
    recorder: HandoffRecorder | None
    step: int
    run_id: str

    @property
    def src(self) -> str:
        return f"expert:{self.region}"

    @property
    def dst(self) -> str:
        return "sweep" if self.for_sweep else "orchestrator"

    @property
    def question_text(self) -> str:
        return f"\n\n# Question\n{self.question}"

    def _seen(self, blocks: tuple[Block, ...]) -> Callable[[str], bool]:
        read = loaded_spans(blocks)

        def seen(value: str) -> bool:
            address = Address.parse(value)
            prior = read.get(self.reader.path(address))
            if prior is None:
                return False
            try:
                return covers(prior, self.reader.read(address).spans)
            except ValueError:
                return False

        return seen

    def _load(self, blocks: tuple[Block, ...], dst: str, started: float) -> None:
        if self.recorder is not None:
            self.recorder.record("load", step=self.step, ts=started, src="repository", dst=dst,
                                 call_run_id=f"{self.run_id}.expert", addresses=shown_addresses(blocks))

    def _answer(self, blocks: tuple[Block, ...], calls: CallBudget, src: str) -> ContextMessage:
        user = "".join(block.text for block in blocks) + self.question_text
        reply = calls.chat([{"role": "system", "content": self.system}, {"role": "user", "content": user}],
                           run_id=f"{self.run_id}.expert", window=self.window, max_tokens=self.output, json_mode=True)
        seen = self._seen(blocks)
        coverage = Coverage([block.address for block in blocks if seen(block.address)])
        message = ContextMessage.from_model(reply.text, src=src, dst=self.src, coverage=coverage)
        claims = [claim if claim.addresses and all(map(seen, claim.addresses)) else replace(claim, basis="inferred")
                  for claim in message.claims if claim.item or claim.addresses or not _EMPTY.fullmatch(claim.text.strip())]
        return replace(message, claims=claims)

    def _merge(self, messages: list[ContextMessage], calls: CallBudget, reserve: int) -> ContextMessage:
        originals = [claim for message in messages for claim in message.claims]
        coverage = Coverage(list(dict.fromkeys(value for message in messages for value in message.coverage.seen)))
        requests = list(dict.fromkeys(value for message in messages for value in message.requests))
        combined = ContextMessage(self.src, self.dst, "finding", _unique(originals), coverage, requests)
        if not originals or not calls.remaining(reserve):
            return combined
        room = self.window - self.output - 300 - tokens.estimate(_MERGE) - tokens.estimate(self.question_text)
        payload, sent = _merge_input(messages, room)
        if not sent:
            return combined
        used = tokens.estimate(payload)
        evidence = []
        addresses = {value for claim in sent for value in claim.addresses}
        readable = dict.fromkeys(value for claim in sent if claim.basis == "read" for value in claim.addresses)
        for value in readable:
            source = Sources.read(self.reader, (value,))
            if source.blocks and used + source.cost <= room:
                used += source.cost
                evidence.extend(source.blocks)
        user = payload + "".join(block.text for block in evidence) + self.question_text
        started = time.time()
        try:
            reply = calls.chat([{"role": "system", "content": _MERGE}, {"role": "user", "content": user}],
                               run_id=f"{self.run_id}.expert", window=self.window, max_tokens=self.output,
                               json_mode=True)
        except (BudgetExhausted, ContextOverflow, LLMError, OSError):
            return combined
        if evidence:
            self._load(tuple(evidence), f"{self.src}/merge", started)
        merged = ContextMessage.from_model(reply.text, src=self.src, dst=self.dst, coverage=coverage)
        items = {(claim.item, claim.polarity) for claim in sent}
        refutes = {claim.refutes for claim in sent}
        findings = [replace(claim, basis=claim.basis if set(claim.addresses) <= readable.keys() else "inferred")
                    for claim in merged.claims if claim.addresses and set(claim.addresses) <= addresses
                    and (not claim.item or (claim.item, claim.polarity) in items) and (not claim.refutes or claim.refutes in refutes)]
        # Carry distinct evidence forward when the reducer omitted or weakened a finding.
        remaining = [prior for prior in originals if not any(
            (prior.item, prior.polarity, prior.refutes, prior.basis) == (new.item, new.polarity, new.refutes, new.basis)
            and set(prior.addresses) <= set(new.addresses) and set(prior.rule_ids) <= set(new.rule_ids)
            and (prior.item or prior.text == new.text) for new in findings)]
        return replace(combined, claims=_unique([*findings, *remaining]),
                       requests=list(dict.fromkeys([*requests, *merged.requests])))

    def ask(self, calls: CallBudget, concurrency: int, *, reserve: int) -> ContextMessage:
        calls.split = True
        concurrency = min(concurrency, MAX_FAN_OUT)
        room = self.window - self.output - 300 - tokens.estimate(self.system) - tokens.estimate(self.question_text)
        available = calls.remaining(reserve)
        capacity = MAX_FAN_OUT ** MAX_DEPTH
        limit = min(capacity, max(0, available - int(available > 1)))
        planned = chunks(self.sources, self.reader, room)
        leaves = list(islice(planned, limit))
        more = next(planned, None) is not None
        reason = "source does not fit the minimum sub-block" if not more else (
            "depth/fan-out limit reached" if limit == capacity else "call cap reached")
        loaded: list[Block] = []
        messages: dict[int, ContextMessage] = {}
        requests: dict[str, None] = {}
        failed = []

        def ask_leaf(job: tuple[int, tuple[Block, ...]]) -> tuple[float, ContextMessage | Exception]:
            i, blocks = job
            started = time.time()
            try:
                return started, self._answer(blocks, calls, f"{self.src}/part-{i + 1}")
            except (BudgetExhausted, ContextOverflow, LLMError, OSError, RecursionError) as exc:
                return started, exc

        if leaves:
            with ThreadPoolExecutor(max_workers=min(concurrency, len(leaves))) as pool:
                for offset in range(0, len(leaves), concurrency):
                    batch = list(enumerate(leaves[offset:offset + concurrency], offset))
                    for (i, blocks), (started, result) in zip(batch, pool.map(ask_leaf, batch), strict=True):
                        if isinstance(result, Exception):
                            if isinstance(result, BudgetExhausted):
                                reason = "call cap or gateway budget reached"
                            else:
                                failed.extend((block, f"sub-expert failed ({type(result).__name__})") for block in blocks)
                            continue
                        loaded.extend(blocks)
                        self._load(blocks, result.src, started)
                        requests.update(dict.fromkeys(result.requests))
                        if result.claims:
                            messages[id(leaves[i])] = result
                            if self.recorder is not None:
                                self.recorder.record("claim", step=self.step, src=result.src, dst=self.src,
                                                     call_run_id=f"{self.run_id}.expert", claims=(
                                                         LogClaim(claim.item or claim.text,
                                                                  tuple(map(log_address, claim.addresses)),
                                                                  "proposed", claim.polarity)
                                                         for claim in result.claims))
                    if calls.denied:
                        break

        def reduce(node: tuple[Branch, ...], *, root: bool = False) -> list[ContextMessage]:
            findings = []
            for child in node:
                if isinstance(child[0], Block):
                    if message := messages.get(id(child)):
                        findings.append(message)
                else:
                    findings.extend(reduce(child))
            if findings and (root or len(findings) > 1):
                return [self._merge(findings, calls, reserve + int(not root))]
            return findings

        merged = reduce(branches(leaves), root=True)
        coverage = self.sources.coverage(tuple(loaded), reason, failed)
        seen = self._seen(tuple(loaded))
        message = merged[0] if merged else ContextMessage(self.src, self.dst, "finding")
        requests.update(dict.fromkeys(message.requests))
        return replace(message, coverage=coverage, requests=[value for value in requests if not seen(value)])
