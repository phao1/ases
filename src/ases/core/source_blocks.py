"""Pack exact repository spans into bounded prompts for experts and reviewers."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ases import tokens
from ases.core.context_sources import log_spans, source_addresses
from ases.core.handoff import Address as LogAddress
from ases.core.messages import Coverage
from ases.knowledge.address import Address
from ases.knowledge.headings import Span, sections
from ases.knowledge.logs import LogChunk, LogRange
from ases.knowledge.resolve import numbered_log_rows, numbered_rows
from ases.knowledge.sources import has_headings
from ases.knowledge.spans import SourceFile, SourceReader, SourceSpan, covers, merge_spans

MAX_DEPTH = 3
MAX_FAN_OUT = 8


def span_address(file: SourceFile, span: Span) -> str:
    lo, hi = span
    start = bisect_right(file.offsets, lo)
    end = bisect_right(file.offsets, max(lo, hi - 1))
    if file.virtual:
        return str(Address("log", file.name, ("template", str(start - 1)))) if start == end and start > 1 else file.virtual
    return str(Address("lines", file.name, start=start, end=end))


@dataclass(frozen=True, slots=True)
class LogExcerpt:
    name: str
    fragments: tuple[LogChunk, ...]


@dataclass(frozen=True, slots=True)
class Block:
    address: str
    source: SourceSpan | LogExcerpt
    text: str
    cost: int

    @property
    def coverage_key(self) -> str:
        return self.source.name if isinstance(self.source, LogExcerpt) else self.source.file.coverage_key

    @property
    def spans(self) -> tuple[Span, ...]:
        if isinstance(self.source, LogExcerpt):
            return tuple((chunk.start, chunk.start + len(chunk.text)) for chunk in self.source.fragments) or ((0, 0),)
        return self.source.spans

    @classmethod
    def render(cls, address: str, source: SourceSpan | LogExcerpt, rows: str | None = None) -> Block:
        if rows is None:
            assert isinstance(source, SourceSpan)
            rows = source.file.numbered(source.spans)
        text = f"### {address}\n{rows}\n\n"
        return cls(address, source, text, tokens.estimate(text))


@dataclass(frozen=True, slots=True)
class Sources:
    parts: dict[str, Block | LogRange]
    missing: tuple[str, ...] = ()

    @classmethod
    def read(cls, reader: SourceReader, addresses: Iterable[str]) -> Sources:
        parts, missing = {}, []
        for value in dict.fromkeys(addresses):
            try:
                source = reader.read(Address.parse(value))
            except ValueError:
                missing.append(value)
            else:
                parts[value] = source if isinstance(source, LogRange) else Block.render(value, source)
        return cls(parts, tuple(missing))

    @property
    def blocks(self) -> tuple[Block, ...]:
        return tuple(part for part in self.parts.values() if isinstance(part, Block))

    def fit(self, room: int, *, complete: bool = False) -> tuple[Block, ...]:
        """Fit whole selections, probing only a bounded portion of any raw log range."""
        if complete and self.missing:
            return ()
        selected = []
        for address, part in self.parts.items():
            block = _whole_log(address, part, room) if isinstance(part, LogRange) else part
            if block is None or block.cost > room:
                if complete:
                    return ()
                continue
            selected.append(block)
            room -= block.cost
        return tuple(selected)

    def coverage(self, loaded: tuple[Block, ...], reason: str,
                 failed: Iterable[tuple[Block, str]] = ()) -> Coverage:
        spans = loaded_spans(loaded)
        errors: dict[str, list[tuple[Span, str]]] = defaultdict(list)
        for block, error in failed:
            errors[block.coverage_key].extend((span, error) for span in block.spans)
        seen, unseen = [], {value: "source unavailable" for value in self.missing}
        for block in self.parts.values():
            # Region inputs use the virtual summary for every log file.
            assert isinstance(block, Block) and isinstance(block.source, SourceSpan)
            file = block.source.file
            available = spans.get(block.coverage_key, ())
            if covers(available, block.spans):
                seen.append(block.address)
                continue
            if file.virtual:
                seen.extend(loc.location for loc in source_addresses(file, available))
            else:
                seen.extend(str(Address("lines", file.name, start=loc.start, end=loc.end))
                            for loc in log_spans(file.name, file.offsets, available))
            for span in block.spans:
                for gap in _gaps(span, available):
                    for skipped, detail in _gap_reasons(gap, errors[block.coverage_key], reason):
                        whole = skipped == span and len(block.spans) == 1
                        pieces = _summary_spans(file, skipped) if file.virtual and not whole else (skipped,)
                        for lo, hi in pieces:
                            address = block.address if whole else span_address(file, (lo, hi))
                            why = detail
                            if lo != hi and (_partial_line(file, lo) or _partial_line(file, hi)
                                             or not whole and address == file.virtual):
                                why += f" (source character offsets {lo}–{hi}, end exclusive)"
                            unseen[address] = why if address not in unseen else f"{unseen[address]} | {why}"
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
        spans[block.coverage_key].extend(block.spans)
    return {name: merge_spans(parts) for name, parts in spans.items()}


def shown_addresses(blocks: Iterable[Block]) -> Iterator[LogAddress]:
    for block in blocks:
        source = block.source
        if isinstance(source, LogExcerpt):
            yield from (LogAddress(source.name, chunk.line, chunk.line)
                        for chunk in source.fragments if chunk.first and chunk.last)
            continue
        file = source.file
        if not file.text:
            yield LogAddress(file.name)
        else:
            yield from source_addresses(file, source.spans)


def _piece(file: SourceFile, span: Span, rows: str | None = None) -> Block:
    return Block.render(span_address(file, span), SourceSpan(file, (span,)), rows)


def _line_pieces(file: SourceFile, span: Span, budget: int) -> Iterator[Block]:
    label = max((file.virtual, span_address(file, (file.offsets[-2], file.offsets[-1]))), key=tokens.estimate)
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


def _summary_spans(file: SourceFile, span: Span) -> Iterator[Span]:
    start, end = span
    for offset in file.offsets[bisect_right(file.offsets, start):bisect_left(file.offsets, end)]:
        yield start, offset
        start = offset
    yield start, end


def _pieces(block: Block, budget: int, definitions: list[Span]) -> Iterator[Block]:
    if block.cost <= budget:
        yield block
        return
    assert isinstance(block.source, SourceSpan)
    file = block.source.file
    if not definitions and has_headings(file.name):
        definitions = [section.span for section in sections(file.text, rst=Path(file.name).suffix.lower() == ".rst")]
    for span in block.source.spans:
        units = _summary_spans(file, span) if file.virtual else _boundaries(span, definitions)
        for unit in units:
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


def _log_pieces(address: str, source: LogRange, budget: int) -> Iterator[Block]:
    room = budget - tokens.estimate(f"### {address}\n\n")
    if room < 12:
        return
    rows, fragments, used = [], [], 0
    for row, fragment in numbered_log_rows(source, room):
        if fragment is None:
            continue
        cost = tokens.estimate(row)
        if rows and used + cost > room:
            yield Block.render(address, LogExcerpt(source.name, tuple(fragments)), "".join(rows).removesuffix("\n"))
            rows, fragments, used = [], [], 0
        rows.append(row)
        fragments.append(fragment)
        used += cost
    body = "".join(rows).removesuffix("\n") if rows else "(empty file)"
    yield Block.render(address, LogExcerpt(source.name, tuple(fragments)), body)


def _whole_log(address: str, source: LogRange, budget: int) -> Block | None:
    try:
        pieces = _log_pieces(address, source, budget)
        first = next(pieces, None)
        return first if first is not None and next(pieces, None) is None else None
    except ValueError:
        return None


def chunks(sources: Sources, reader: SourceReader, budget: int) -> Iterator[tuple[Block, ...]]:
    """Keep files together where possible, then definitions, headings and line ranges."""
    large = {part.source.file.name: part.source.file for part in sources.parts.values()
             if isinstance(part, Block) and isinstance(part.source, SourceSpan) and part.cost > budget}
    definitions: dict[str, list[Span]] = defaultdict(list)
    if large and reader.graph is not None:
        for symbol in reader.graph.symbols.values():
            if ((file := large.get(symbol.file)) is not None and symbol.kind in {"class", "function", "method"}
                    and 1 <= symbol.lineno <= symbol.end_lineno < len(file.offsets)):
                definitions[symbol.file].append((file.offsets[symbol.lineno - 1], file.offsets[symbol.end_lineno]))
        for spans in definitions.values():
            spans.sort(key=lambda span: (span[0], -span[1]))
    batch, used = [], 0
    for address, source in sources.parts.items():
        pieces = (_log_pieces(address, source, budget) if isinstance(source, LogRange)
                  else _pieces(source, budget, definitions.get(source.coverage_key, [])))
        try:
            for part in pieces:
                if batch and used + part.cost > budget:
                    yield tuple(batch)
                    batch, used = [], 0
                batch.append(part)
                used += part.cost
        except ValueError:
            # A streamed log range can fail while reading. Any unsent spans remain uncovered.
            continue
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
