"""Deliver bounded primary source and match model quotes against delivered lines."""

from __future__ import annotations

import json
import time
from bisect import bisect_right
from dataclasses import dataclass
from itertools import islice

from ases import tokens
from ases.core.call_budget import CallBudget
from ases.core.handoff import HandoffRecorder
from ases.core.source_blocks import MAX_DEPTH, MAX_FAN_OUT, Block, Sources, chunks, loaded_spans, shown_addresses
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMError
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.spans import SourceReader, SourceSpan, covers

_EXTRACT = """Locate primary evidence for the disputed claims. Use only this source sub-block.
Return JSON {"quotes": ["verbatim source line or excerpt", ...]} with up to four short excerpts.
Select lines useful for evaluating either claim. Return an empty list if this part has no relevant evidence."""


def excerpt(quote: object, blocks: tuple[Block, ...]) -> Block | None:
    if not isinstance(quote, str) or not quote.strip() or len(quote.splitlines()) != 1 or "\n" in quote or "\r" in quote:
        return None
    for block in blocks:
        file = block.source.file
        for start, end in block.source.spans:
            i = file.text.find(quote, start, end)
            if i >= 0:
                line = bisect_right(file.offsets, i)
                address = str(Address("lines", file.name, start=line, end=line))
                return Block.render(address, SourceSpan(file, ((i, i + len(quote)),)))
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
        if sources.cost <= room:
            return Evidence(sources.blocks, loaded_spans(sources.blocks))
        excerpts: dict[tuple[str, tuple[Span, ...]], Block] = {}
        read = []
        leaf_room = min(room, self.room(_EXTRACT, prompt))
        for block in islice(chunks(sources, self.reader, leaf_room), MAX_FAN_OUT ** MAX_DEPTH):
            data, called = self.ask(_EXTRACT, prompt, block, "conflict-source", reserve=reserve)
            if not called or self.calls.denied:
                break
            if isinstance(quotes := data.get("quotes"), list):
                for quote in quotes[:4]:
                    if proof := excerpt(quote, block):
                        excerpts[proof.source.file.name, proof.source.spans] = proof
            # The valid schema also attests delivery of source that had no relevant excerpt.
            if isinstance(quotes, list):
                read.extend(block)
        spans = loaded_spans(read)
        if any(not covers(spans.get(block.source.file.name, ()), block.source.spans) for block in sources.blocks):
            return Evidence((), {})
        return Evidence(tuple(excerpts.values()), spans)
