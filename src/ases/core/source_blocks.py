"""Pack exact repository spans into bounded prompts for experts and reviewers."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ases import tokens
from ases.core.context_sources import log_spans
from ases.core.handoff import Address as LogAddress
from ases.core.messages import Coverage
from ases.knowledge.address import Address
from ases.knowledge.headings import Span, sections
from ases.knowledge.resolve import numbered_rows
from ases.knowledge.sources import has_headings
from ases.knowledge.spans import SourceFile, SourceReader, SourceSpan, covers, merge_spans

MAX_DEPTH = 3
MAX_FAN_OUT = 8


def _lines(file: SourceFile, span: Span) -> Address:
    lo, hi = span
    return Address("lines", file.name, start=bisect_right(file.offsets, lo),
                   end=bisect_right(file.offsets, max(lo, hi - 1)))


@dataclass(frozen=True, slots=True)
class Block:
    address: str
    source: SourceSpan
    text: str
    cost: int

    @classmethod
    def render(cls, address: str, source: SourceSpan, rows: str | None = None) -> Block:
        if rows is None:
            rows = source.file.numbered(source.spans)
        text = f"### {address}\n{rows}\n\n"
        return cls(address, source, text, tokens.estimate(text))


@dataclass(frozen=True, slots=True)
class Sources:
    blocks: tuple[Block, ...]
    missing: tuple[str, ...] = ()

    @classmethod
    def read(cls, reader: SourceReader, addresses: Iterable[str]) -> Sources:
        blocks, missing = [], []
        for value in dict.fromkeys(addresses):
            try:
                source = reader.read(Address.parse(value))
            except ValueError:
                missing.append(value)
            else:
                blocks.append(Block.render(value, source))
        return cls(tuple(blocks), tuple(missing))

    @property
    def cost(self) -> int:
        return sum(block.cost for block in self.blocks)

    def coverage(self, loaded: tuple[Block, ...], reason: str,
                 failed: Iterable[tuple[Block, str]] = ()) -> Coverage:
        spans = loaded_spans(loaded)
        errors: dict[str, list[tuple[Span, str]]] = defaultdict(list)
        for block, error in failed:
            errors[block.source.file.name].extend((span, error) for span in block.source.spans)
        seen, unseen = [], {value: "source unavailable" for value in self.missing}
        for block in self.blocks:
            file = block.source.file
            available = spans.get(file.name, ())
            if covers(available, block.source.spans):
                seen.append(block.address)
                continue
            seen.extend(str(Address("lines", file.name, start=loc.start, end=loc.end))
                        for loc in log_spans(file.name, file.offsets, available))
            for span in block.source.spans:
                for gap in _gaps(span, available):
                    for skipped, detail in _gap_reasons(gap, errors[file.name], reason):
                        address = (block.address if skipped == span and len(block.source.spans) == 1
                                   else str(_lines(file, skipped)))
                        lo, hi = skipped
                        if lo != hi and (_partial_line(file, lo) or _partial_line(file, hi)):
                            detail += f" (source character offsets {lo}–{hi}, end exclusive)"
                        unseen[address] = detail if address not in unseen else f"{unseen[address]} | {detail}"
        return Coverage(list(dict.fromkeys(seen)), list(unseen), unseen)


def _gaps(span: Span, available: tuple[Span, ...]) -> Iterator[Span]:
    lo, hi = span
    if lo == hi:
        if not covers(available, (span,)):
            yield span
        return
    for start, end in available:
        if start >= hi:
            break
        if end <= lo:
            continue
        if lo < start:
            yield lo, start
        lo = end
    if lo < hi:
        yield lo, hi


def _partial_line(file: SourceFile, offset: int) -> bool:
    return offset != file.offsets[bisect_left(file.offsets, offset)]


def _gap_reasons(gap: Span, errors: list[tuple[Span, str]], reason: str) -> Iterator[tuple[Span, str]]:
    lo, hi = gap
    if lo == hi:
        yield gap, next((error for span, error in errors if span == gap), reason)
        return
    for (start, end), error in sorted(errors):
        if start >= hi:
            break
        if end > lo and error != reason:
            if lo < start:
                yield (lo, start), reason
            yield (max(lo, start), min(hi, end)), error
            lo = end
    if lo < hi:
        yield (lo, hi), reason


def loaded_spans(blocks: Iterable[Block]) -> dict[str, tuple[Span, ...]]:
    spans: dict[str, list[Span]] = defaultdict(list)
    for block in blocks:
        spans[block.source.file.name].extend(block.source.spans)
    return {name: merge_spans(parts) for name, parts in spans.items()}


def shown_addresses(blocks: Iterable[Block]) -> Iterator[LogAddress]:
    for block in blocks:
        file = block.source.file
        if not file.text:
            yield LogAddress(file.name)
        else:
            yield from log_spans(file.name, file.offsets, block.source.spans)


def _piece(file: SourceFile, span: Span, rows: str | None = None) -> Block:
    return Block.render(str(_lines(file, span)), SourceSpan(file, (span,)), rows)


def _line_pieces(file: SourceFile, span: Span, budget: int) -> Iterator[Block]:
    last_line = len(file.offsets) - 1
    label = Address("lines", file.name, start=last_line, end=last_line)
    room = budget - tokens.estimate(f"### {label}\n\n")
    if room < 12:
        return
    rows, used, lo, hi = [], 0, span[0], span[0]
    for row, offsets in numbered_rows(SourceSpan(file, (span,)), room):
        if offsets is None:
            continue
        cost = tokens.estimate(row)
        if rows and used + cost > room:
            yield _piece(file, (lo, hi), "".join(rows).removesuffix("\n"))
            lo, rows, used = offsets[0], [], 0
        rows.append(row)
        hi = offsets[1]
        used += cost
    if rows:
        yield _piece(file, (lo, hi), "".join(rows).removesuffix("\n"))


def _boundaries(span: Span, definitions: list[Span]) -> Iterator[Span]:
    """Prefer outer definitions, keeping the text between definitions as well."""
    first, end = span
    for lo, hi in definitions:
        if first <= lo < hi <= end:
            if first < lo:
                yield first, lo
            yield lo, hi
            first = hi
    if first < end:
        yield first, end


def _pieces(block: Block, budget: int, definitions: list[Span]) -> Iterator[Block]:
    if block.cost <= budget:
        yield block
        return
    file = block.source.file
    if not definitions and has_headings(file.name):
        definitions = [section.span for section in sections(file.text, rst=Path(file.name).suffix.lower() == ".rst")]
    for span in block.source.spans:
        for unit in _boundaries(span, definitions):
            part = _piece(file, unit)
            if part.cost <= budget:
                yield part
                continue
            inner = [bounds for bounds in definitions if bounds != unit]
            for subunit in _boundaries(unit, inner):
                part = _piece(file, subunit)
                if part.cost <= budget:
                    yield part
                else:
                    yield from _line_pieces(file, subunit, budget)


def chunks(sources: Sources, reader: SourceReader, budget: int) -> Iterator[tuple[Block, ...]]:
    """Keep files together where possible, then definitions, headings and line ranges."""
    large = {block.source.file.name: block.source.file for block in sources.blocks if block.cost > budget}
    definitions: dict[str, list[Span]] = defaultdict(list)
    if large and reader.graph is not None:
        for symbol in reader.graph.symbols.values():
            if ((file := large.get(symbol.file)) is not None and symbol.kind in {"class", "function", "method"}
                    and 1 <= symbol.lineno <= symbol.end_lineno < len(file.offsets)):
                definitions[symbol.file].append((file.offsets[symbol.lineno - 1], file.offsets[symbol.end_lineno]))
        for spans in definitions.values():
            spans.sort(key=lambda span: (span[0], -span[1]))
    batch, used = [], 0
    for block in sources.blocks:
        for part in _pieces(block, budget, definitions.get(block.source.file.name, [])):
            if batch and used + part.cost > budget:
                yield tuple(batch)
                batch, used = [], 0
            batch.append(part)
            used += part.cost
    if batch:
        yield tuple(batch)


type Branch = tuple[Block, ...] | tuple[Branch, ...]


def branches(leaves: list[tuple[Block, ...]], depth: int = MAX_DEPTH) -> tuple[Branch, ...]:
    """Group consecutive leaves into a tree with at most eight children per node."""
    if len(leaves) <= MAX_FAN_OUT:
        return tuple(leaves)
    width = (len(leaves) + MAX_FAN_OUT - 1) // MAX_FAN_OUT
    assert depth > 1 and width <= MAX_FAN_OUT ** (depth - 1)
    return tuple(branches(leaves[i:i + width], depth - 1) for i in range(0, len(leaves), width))
