"""Deliver bounded primary source and match model quotes against delivered lines."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from itertools import islice

from ases import tokens
from ases.core.call_budget import CallBudget
from ases.core.handoff import HandoffRecorder
from ases.core.source_blocks import (
    MAX_DEPTH, MAX_FAN_OUT, Block, LogExcerpt, Sources, chunks, loaded_spans, shown_addresses, span_address,
)
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMError
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.logs import LogChunk
from ases.knowledge.spans import SourceReader, SourceSpan, merge_spans

_EXTRACT = """Locate primary evidence for the disputed claims. Use only this source sub-block.
Return JSON {"quotes": ["verbatim source line or excerpt", ...]} with up to four short excerpts.
Select lines useful for evaluating either claim. Return an empty list if this part has no relevant evidence."""


def excerpt(quote: object, blocks: tuple[Block, ...]) -> Block | None:
    if not isinstance(quote, str) or not quote.strip() or len(quote.splitlines()) != 1 or "\n" in quote or "\r" in quote:
        return None
    for block in blocks:
        source = block.source
        if isinstance(source, LogExcerpt):
            for chunk in source.fragments:
                if (offset := chunk.text.find(quote)) >= 0:
                    address = Address("log", source.name, start=chunk.line, end=chunk.line)
                    fragment = LogChunk(chunk.line, chunk.start + offset, quote, False, False)
                    return Block.render(str(address), LogExcerpt(source.name, (fragment,)), f"{chunk.line}| {quote}")
            continue
        file = source.file
        for start, end in source.spans:
            i = file.text.find(quote, start, end)
            if i >= 0:
                span = (i, i + len(quote))
                return Block.render(span_address(file, span), SourceSpan(file, (span,)))
    return None


def fitting(blocks: tuple[Block, ...], room: int) -> tuple[Block, ...]:
    selected = []
    for block in blocks:
        if block.cost <= room:
            selected.append(block)
            room -= block.cost
    return tuple(selected)


@dataclass(frozen=True, slots=True)
class Evidence:
    blocks: tuple[Block, ...]
    read: dict[str, tuple[Span, ...]]


@dataclass(frozen=True, slots=True)
class ReviewSource:
    reader: SourceReader
    calls: CallBudget
    window: int
    run_id: str
    step: int
    recorder: HandoffRecorder | None

    @property
    def output(self) -> int:
        return min(512, max(1, self.window // 5))

    def room(self, system: str, prompt: str, *, output: int | None = None) -> int:
        return self.window - (output or self.output) - 200 - tokens.estimate(system) - tokens.estimate(prompt)

    def ask(self, system: str, prompt: str, blocks: tuple[Block, ...], role: str, *, reserve: int,
            output: int | None = None) -> tuple[dict, bool]:
        if (not self.calls.remaining(reserve)
                or sum(block.cost for block in blocks) > self.room(system, prompt, output=output)):
            return {}, False
        call_run = f"{self.run_id}.{role}"
        started = time.time()
        try:
            reply = self.calls.chat([{"role": "system", "content": system},
                                     {"role": "user", "content": prompt + "".join(block.text for block in blocks)}],
                                    run_id=call_run, window=self.window, max_tokens=output or self.output,
                                    json_mode=True)
        except (BudgetExhausted, ContextOverflow, LLMError, OSError):
            return {}, True
        if self.recorder is not None:
            self.recorder.record("load", step=self.step, ts=started, src="repository",
                                 dst="orchestrator" if role == "recheck" else role, call_run_id=call_run,
                                 addresses=shown_addresses(blocks))
        try:
            data = json.loads(reply.text)
        except (ValueError, RecursionError):
            data = {}
        return (data if isinstance(data, dict) else {}), True

    def gather(self, sources: Sources, prompt: str, room: int, *, reserve: int) -> Evidence:
        if sources.missing or room <= 0:
            return Evidence((), {})
        if blocks := sources.fit(room, complete=True):
            return Evidence(blocks, loaded_spans(blocks))
        excerpts: dict[tuple[str, tuple[Span, ...]], Block] = {}
        read: dict[str, tuple[Span, ...]] = {}
        leaf_room = min(room, self.room(_EXTRACT, prompt))
        for block in islice(chunks(sources, self.reader, leaf_room), MAX_FAN_OUT ** MAX_DEPTH):
            data, called = self.ask(_EXTRACT, prompt, block, "conflict-source", reserve=reserve)
            if not called or self.calls.denied:
                break
            if isinstance(quotes := data.get("quotes"), list):
                for quote in quotes[:4]:
                    if proof := excerpt(quote, block):
                        excerpts[proof.coverage_key, proof.spans] = proof
                # Record delivered spans even when the sub-block had no relevant excerpt.
                for key, spans in loaded_spans(block).items():
                    read[key] = merge_spans((*read.get(key, ()), *spans))
        for address in map(Address.parse, sources.parts):
            if not self.reader.covered(address, read.get(self.reader.coverage_key(address), ())):
                return Evidence((), {})
        return Evidence(tuple(excerpts.values()), read)
