"""Select consult scopes and pack addressable source within a token budget."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ases import tokens
from ases.core.context_sources import source_addresses
from ases.core.handoff import Address as LogAddress
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.logs import LogRange, is_log
from ases.knowledge.resolve import numbered_rows
from ases.knowledge.spans import SourceReader, SourceSpan, merge_spans
from ases.knowledge.tree import source_kind

if TYPE_CHECKING:
    from ases.core.orchestrator import Index


@dataclass(frozen=True)
class ScopedRegion:
    id: str
    addresses: tuple[Address, ...]


def scoped_regions(idx: Index, scope: str, *, allow_nodes: bool = True) -> list[ScopedRegion]:
    view = idx.knowledge
    regions = {region.id: region for region in idx.regions}
    owners = {path: region.id for region in idx.regions for path in region.files}
    selected: dict[str, dict[Address, None]] = defaultdict(dict)

    def add(address: Address, path: str) -> None:
        selected[path][address] = None

    def add_file(path: str) -> None:
        add(Address("log", path, ("summary",)) if view is not None and is_log(path) else Address("file", path), path)

    def add_node(node_id: str) -> None:
        assert view is not None
        node = view.tree.nodes[node_id]
        if node.kind == "region" and node.top_units:
            owner = owners[view.graph.targets[node.top_units[0]]]
            for path in regions[owner].files:
                add_file(path)
        elif node.address:
            add(Address.parse(node.address), view.graph.targets[node.address])
        else:
            for child in node.children:
                add_node(child)

    for selector in dict.fromkeys(re.split(r"[,\s+]+", scope.strip())):
        if selector in regions:
            for path in regions[selector].files:
                add_file(path)
        elif allow_nodes and view is not None and selector in view.tree.nodes:
            add_node(selector)
        elif selector in {"docs", "config", "code"}:
            for path in owners:
                kind = view.graph.kinds.get(path) if view is not None else None
                if (kind or source_kind(path)) != selector:
                    continue
                if selector == "docs" and view is not None:
                    for unit in view.graph.units[path]:
                        add(Address.parse(unit.address), path)
                else:
                    add_file(path)
        else:
            choices = "a node, region" if allow_nodes else "a region"
            raise ValueError(f"Unknown consult scope {selector!r}. Use {choices}, docs, config or code.")

    result = []
    for region in idx.regions:
        addresses = []
        for path in region.files:
            choices = selected.get(path, {})
            file = Address("file", path)
            addresses.extend((file,) if file in choices else choices)
        if addresses:
            result.append(ScopedRegion(region.id, tuple(addresses)))
    return result


@dataclass(frozen=True)
class _Piece:
    text: str
    source: SourceSpan
    seen: tuple[str, ...]
    unseen: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceChunk:
    region: str
    part: int
    pieces: tuple[_Piece, ...]

    @property
    def text(self) -> str:
        return "".join(piece.text for piece in self.pieces)

    @property
    def seen(self) -> list[str]:
        return list(dict.fromkeys(address for piece in self.pieces for address in piece.seen))

    @property
    def unseen(self) -> list[str]:
        return list(dict.fromkeys(address for piece in self.pieces for address in piece.unseen))

    def spans(self) -> dict[str, tuple[Span, ...]]:
        by_path = defaultdict(list)
        for piece in self.pieces:
            by_path[piece.source.file.coverage_key].extend(piece.source.spans)
        return {path: merge_spans(spans) for path, spans in by_path.items()}

    def log_addresses(self) -> Iterator[LogAddress]:
        files = {piece.source.file.coverage_key: piece.source.file for piece in self.pieces}
        for path, spans in self.spans().items():
            yield from source_addresses(files[path], spans)


def _pieces(address: Address, source: SourceSpan, budget: int) -> Iterator[_Piece]:
    header = f"### {address}\n"
    body_budget = budget - tokens.estimate(header + "\n")
    if body_budget < 12:
        raise ValueError(f"Consult source address exceeds the source budget: {address}")
    file = source.file
    # Avoid breaking apart a document section or other unit that fits by itself.
    text = header + (file.numbered(source.spans) or "(empty source)") + "\n\n"
    if tokens.estimate(text) <= budget:
        yield _Piece(text, source, (str(address),))
        return

    def piece(rows: list[str], spans: list[Span]) -> _Piece:
        stitched = merge_spans(spans)
        locs = source_addresses(file, stitched)
        seen = tuple(str(Address("lines", file.name, start=loc.start, end=loc.end))
                     if loc.start is not None else str(loc) for loc in locs)
        return _Piece(header + "".join(rows) + "\n", SourceSpan(file, stitched), seen, (str(address),))

    rows, spans, used = [], [], 0
    for row, span in numbered_rows(source, body_budget):
        cost = tokens.estimate(row)
        if rows and used + cost > body_budget:
            yield piece(rows, spans)
            rows, spans, used = [], [], 0
        rows.append(row)
        if span is not None:
            spans.append(span)
        used += cost
    if rows:
        yield piece(rows, spans)


def source_chunks(regions: list[ScopedRegion], reader: SourceReader, budget: int,
                  failures: list[str]) -> Iterator[SourceChunk]:
    for region in regions:
        parts, used, number = [], 0, 1
        for address in region.addresses:
            try:
                source = reader.read(address)
                if isinstance(source, LogRange):
                    raise ValueError("Use a log summary or template in consult.")
                for piece in _pieces(address, source, budget):
                    cost = tokens.estimate(piece.text)
                    if parts and used + cost > budget:
                        yield SourceChunk(region.id, number, tuple(parts))
                        parts, used = [], 0
                        number += 1
                    parts.append(piece)
                    used += cost
            except ValueError as exc:
                failures.append(f"{region.id}: {exc}")
        if parts:
            yield SourceChunk(region.id, number, tuple(parts))
