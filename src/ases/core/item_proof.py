"""Bind pending item verdicts to one complete, numbered row of the proposed declaration."""

from __future__ import annotations

from collections.abc import Iterable

from ases.core.source_blocks import Block, Sources
from ases.knowledge.address import Address
from ases.knowledge.spans import SourceReader, SourceSpan

VERIFY_ITEM = """Verify this single proposed audit item against the rule in the question.
The first source is the item's declaration. Other sources are context only.
Return JSON {"verdict":"verified|refuted|undecidable", "line":17, "quote":"complete source row"}.
Use verified if the item belongs in the requested list, refuted if it does not. Cite the numbered
row from the FIRST source that supports your decision. Copy the entire displayed row after the
number and |, with no ellipsis. If evidence is insufficient use undecidable."""


def _target(reader: SourceReader, item: str) -> str | None:
    try:
        parsed = Address.parse(item)
    except ValueError:
        return None
    if parsed.kind == "key":
        return str(parsed)
    if parsed.kind not in {"file", "symbol"} or reader.graph is None:
        return None
    name = parsed.symbol if parsed.kind == "symbol" else item
    graph = reader.graph
    if graph.overloads(name):
        return None
    target = graph.definition(name)
    if target is None:
        # An exact, unique suffix is allowed. Never pick one of several homonyms.
        matches = [ident for ident in graph.resolve(name) if ident.endswith("." + name)]
        if len(matches) != 1:
            return None
        target = graph.definition(matches[0])
    if target is None or target.kind not in {"class", "function", "method"}:
        return None
    return str(Address("symbol", symbol=target.id))


def item_blocks(reader: SourceReader, item: str, witnesses: Iterable[tuple[str, ...]],
                room: int) -> tuple[Block, ...]:
    """Keep one complete witness bundle if possible. A partial declaration cannot authorize a verdict."""
    target = _target(reader, item)
    if not target:
        return ()
    primary = Sources.read(reader, [target]).fit(room, complete=True)
    if not primary:
        return ()
    spare = room - primary[0].cost
    for addresses in witnesses:
        extra = tuple(addr for addr in addresses if addr != target)
        if not extra:
            return primary
        context = Sources.read(reader, extra).fit(spare, complete=True)
        if context:
            return (*primary, *context)
    return primary


def proof_address(primary: Block, line: object, quote: object) -> str | None:
    """Check the exact intersection of a delivered source span and a physical line.

    In particular, two JSON keys can share a line without sharing a source span.
    Do not search the whole file or parse model-visible markdown headers.
    """
    source = primary.source
    if (not isinstance(source, SourceSpan) or type(line) is not int or not 1 <= line < len(source.file.offsets)
            or not isinstance(quote, str) or len(quote.splitlines(keepends=True)) != 1
            or "\n" in quote or "\r" in quote or not any(c.isalnum() for c in quote)):
        return None
    file = source.file
    lo, hi = file.offsets[line - 1:line + 1]
    for start, end in source.spans:
        if start < hi and lo < end and file.text[max(lo, start):min(hi, end)].strip() == quote.strip():
            return str(Address("lines", file.name, start=line, end=line))
    return None
