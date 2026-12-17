"""Attempt-local navigation and source reads. Never retain returned source text."""

from __future__ import annotations

import os
import re
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ases import tokens
from ases.core.answer_review import address_refs
from ases.core.blackboard import Entry, item_key
from ases.core.handoff import Address
from ases.core.handoff_context import source_addresses
from ases.core.protocol import Action
from ases.core.protocol_run import answer_items
from ases.core.source_metrics import hits_evidence, summarize_steps
from ases.index.codegraph import CodeGraph
from ases.knowledge.address import Address as SourceAddress
from ases.knowledge.logs import LogRange
from ases.knowledge.spans import SourceReader
from ases.knowledge.tree import KnowledgeTree

if TYPE_CHECKING:
    from ases.core.orchestrator import Index


def enabled() -> bool:
    return os.getenv("ASES_SOURCE_METRICS", "1").strip().lower() not in {"0", "off", "false", "no"}


def resolve_ranges(value: str, reader: SourceReader) -> tuple[Address, ...]:
    """Map a canonical citation to physical lines. Preserve gaps in structured declarations."""
    try:
        addr = SourceAddress.parse(value)
        if addr.kind == "symbol":
            symbol = reader.graph.definition(addr.symbol) if reader.graph else None
            return (Address(symbol.file, symbol.lineno, symbol.end_lineno),) if symbol else ()
        if addr.start or addr.kind == "file":
            return (Address(addr.path, addr.start or None, addr.end or None),)
        source = reader.read(addr)
        if isinstance(source, LogRange):
            return (Address(source.name, source.first, source.last),)
        offsets = source.file.offsets
        return tuple(Address(source.file.coverage_key, bisect_right(offsets, start), bisect_left(offsets, end))
                     for start, end in source.spans if start < end)
    except (ValueError, OSError, RecursionError):
        return ()


def final_evidence(reader: SourceReader, kind: str, value: object, text: str, explicit: object = None,
                   entries: Iterable[Entry] = (), files: Collection[str] = ()) -> tuple[Address, ...]:
    """Use the published answer, including only board support for selected items or cited IDs."""
    items = answer_items(kind, value, text) or []
    keys = {item_key(item, reader.graph) for item in items} if entries else set()
    # Address.parse permits trailing punctuation in a heading or symbol. Strip sentence
    # punctuation in prose, leaving explicit addresses intact.
    prose = re.sub(r"[.。，；、]+(?=\s|$)", " ", text)
    refs = address_refs(prose, explicit)
    for token in re.split(r"""[\s`'"\[\]{},;()]+""", prose):
        if token and (token in files or reader.graph and token in reader.graph.files):
            refs.append(str(SourceAddress("file", token)))
    ids = set(re.findall(r"\bc[0-9]{6,}\b", text))
    for entry in entries:
        if entry.status not in {"proposed", "verified"} or entry.polarity == "negative":
            continue
        if entry.id in ids or keys and item_key(entry.item or entry.claim, reader.graph) in keys:
            refs.extend(entry.addresses)
    # Audit answers often consist solely of symbol names. Resolve those only when
    # the answer has not already supplied more precise evidence in the same file.
    cited = tuple(span for ref in dict.fromkeys(refs) for span in resolve_ranges(ref, reader))
    definitions = []
    for item in items:
        if reader.graph and (symbol := reader.graph.definition(item.removeprefix("sym:"))):
            if not any(span.location == symbol.file for span in cited):
                definitions.append(Address(symbol.file, symbol.lineno, symbol.end_lineno))
    return tuple(dict.fromkeys((*cited, *definitions)))


def _numbered_ranges(path: str, text: str) -> tuple[Address, ...]:
    # Numbered pages can contain partial lines and disjoint rows (e.g. a configuration key).
    ranges: list[Address] = []
    for match in re.finditer(r"(?m)^([1-9]\d{0,10})\| ", text):
        number = int(match[1])
        if ranges and number <= (ranges[-1].end or 0) + 1:
            ranges[-1] = Address(path, ranges[-1].start, number)
        else:
            ranges.append(Address(path, number, number))
    return tuple(ranges)


def retrieved(action: Action, text: str, graph: CodeGraph) -> tuple[str, tuple[Address, ...]] | None:
    """Only successful direct reads count, using the returned page, never the requested extent."""
    if action.action in {"read_symbol", "read_file"} and text.startswith("# ") and not text.startswith("# log:"):
        spans = tuple(a for a in source_addresses(action.action, text) if a.start is not None)
        if not spans:
            return None
        if action.action == "read_symbol":
            return str(SourceAddress("symbol", symbol=text.split(maxsplit=2)[1])), spans
        first = spans[0]
        return str(SourceAddress("lines", first.location, start=first.start, end=first.end)), spans
    if action.action in {"read", "read_file"}:
        try:
            if action.action == "read":
                addr = SourceAddress.parse(action.args.get("address"))
            else:
                addr = SourceAddress.parse(text.splitlines()[0].removeprefix("# "))
        except (ValueError, IndexError):
            return None
        path = addr.path
        if addr.kind == "symbol":
            symbol = graph.definition(addr.symbol)
            if symbol is None:
                return None
            path = symbol.file
        elif addr.kind == "log" and addr.parts:
            path = str(SourceAddress("log", path, ("summary",)))
        if spans := _numbered_ranges(path, text):
            return str(addr), spans
    return None


@dataclass(frozen=True)
class _Scope:
    depth: int
    kind: str
    ranges: tuple[Address, ...] = ()
    units: tuple[str, ...] = ()


class SourceTrace:
    """Resolve the scope while the selected index is current, score it after final review."""

    def __init__(self, index: Index, *, hierarchy: bool, show_map: bool = True) -> None:
        self.index = index
        self.hierarchy = hierarchy
        self.show_map = show_map
        self.visits: list[tuple[dict, _Scope]] = []
        self.reads: list[tuple[dict, tuple[Address, ...]]] = []
        self._tree: KnowledgeTree | None = None
        self._depth: dict[str, int] = {}
        self._scopes: dict[str, _Scope] = {}
        self.explicit: object = None
        self.derivation = ""

    def _node(self, key: str) -> _Scope | None:
        view = self.index.knowledge
        if not view or key not in view.tree.nodes:
            return None
        tree = view.tree
        if self._tree is not tree:
            self._tree = tree
            self._scopes.clear()
            self._depth = {tree.root: 1}
            pending = [tree.root]
            while pending:
                parent = pending.pop()
                children = tree.nodes[parent].children
                self._depth.update(dict.fromkeys(children, self._depth[parent] + 1))
                pending.extend(children)
        if key not in self._scopes:
            node = tree.nodes[key]
            pending, leaves = [key], []
            while pending:
                child = tree.nodes[pending.pop()]
                if child.address:
                    leaves.append(child.address)
                pending.extend(child.children)
            if node.kind in {"unit", "unit_group"}:
                scope = _Scope(self._depth[key], node.kind, units=tuple(leaves))
            else:
                paths = dict.fromkeys(view.graph.targets[a] for a in leaves)
                scope = _Scope(self._depth[key], node.kind, tuple(map(Address, paths)))
            self._scopes[key] = scope
        return self._scopes[key]

    def observe(self, step: dict, action: Action, text: str) -> None:
        scope = None
        if result := retrieved(action, text, self.index.graph):
            key, ranges = result
            read = step["retrieval"] = {"address": key, "tokens": tokens.estimate(text),
                                       "ranges": [str(span) for span in ranges]}
            self.reads.append((read, ranges))
            if not self.hierarchy and self.show_map:
                scope = _Scope(1, "source", ranges)
        elif self.hierarchy and action.action == "expand" and not text.startswith(("Page must", "Expand budget")):
            key = str(action.args.get("node", ""))
            scope = self._node(key)
        elif not self.hierarchy and self.show_map:
            if action.action == "ask_region":
                key = str(action.args.get("region", ""))
                region = next((r for r in self.index.regions if r.id == key), None)
                if region and not text.startswith("Expert call cap"):
                    scope = _Scope(1, "region", tuple(map(Address, region.files)))
            elif action.action == "list_regions" and text.startswith("Region directory page "):
                key = "regions:" + str(action.args.get("page", 1))
                shown = {file for row in text.splitlines()[1:] for file in row.partition(": ")[2].split()}
                files = [path for region in self.index.regions for path in region.files if path in shown]
                scope = _Scope(1, "directory", tuple(map(Address, files)))
        if scope:
            visit = step["expansion"] = {"node": key, "depth": scope.depth, "kind": scope.kind}
            self.visits.append((visit, scope))

    def finish(self, meta: dict, kind: str, value: object, text: str, entries: Iterable[Entry] = (),
               extra: tuple[Address, ...] = ()) -> None:
        idx = self.index
        if not self.visits and not self.reads:
            meta["source_metrics"] = summarize_steps(())
            return
        reader = SourceReader(idx.graph.root, idx.graph, omit=idx.knowledge.omit if idx.knowledge else idx.omit)
        files = idx.knowledge.graph.files if idx.knowledge else {span.location for _, spans in self.reads for span in spans}
        evidence = () if meta.get("error") else (*extra, *final_evidence(
            reader, kind, value, text + "\n" + self.derivation, self.explicit, entries, files))
        for read, ranges in self.reads:
            read["hit"] = hits_evidence(ranges, evidence)
        for visit, scope in self.visits:
            visit["used"] = hits_evidence(scope.ranges, evidence) or bool(evidence) and any(
                hits_evidence(resolve_ranges(unit, reader), evidence) for unit in scope.units)
        meta["source_metrics"] = summarize_steps(meta["trace"])
