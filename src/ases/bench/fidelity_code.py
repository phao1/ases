"""Match benchmark items to Python definitions, source reads and model claims."""

from __future__ import annotations

import os
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ases.core import tools
from ases.core.grep import TOOLS_VERSION
from ases.core.handoff import Address, Claim
from ases.core.handoff_context import citations, source_addresses
from ases.core.orchestrator import Budgets, grep_observation
from ases.core.protocol import Action
from ases.index import codegraph, partition
from ases.knowledge.address import Address as SourceAddress
from ases.knowledge.spans import SourceReader

from .grade import (_AUDIT_MARKER, _AUDIT_NAME, _DOTTED_NAME, _audit_entries, synthdocs_audit_entries,
                    synthdocs_item)
from .schema import SYNTHDOCS_TYPES, Task

TASK_TYPES = {"T2", "T6", "R6", *SYNTHDOCS_TYPES}
_NUMERIC = {"T2", "T8"}
_KNOWLEDGE_ADDRESS = re.compile(r"(?:sym:|key:)[\w%./#-]+|[\w%./-]+#[\w%./-]+")
_IDENTIFIER = re.compile(r"(?<![\w./])[^\W\d]\w*(?:\.[^\W\d]\w*)*(?![\w/])")
_A_WORD = re.compile(r"[^\W\d]\w*")
_PYTHON_PATH = re.compile(r"(?<![\w./-])(?:[\w./-]+/)?[\w.-]+\.py\b")
_FINDING = re.compile(r"\b(?:candidates?|suspects?|violat\w*|deviat\w*|mutat\w*|anomal\w*|"
                      r"changed|wrong|incorrect|buggy|broken|outliers?|contradict\w*)\b", re.I)
_FINDING_LABEL = re.compile(r"[\s*]*(?:confirmed )?(?:deviation|violation|anomaly)[\s.!*]*", re.I)
_EXPLORATION = re.compile(r"\b(?:let me|whether|(?:check|scan|search|look)(?:ing)? for|"
                          r"for any|possible (?:deviations|violations|anomalies))\b", re.I)
_NEGATION = re.compile(r"\b(?:no|not|none|normal|correct|expected|unchanged|exclude\w*|ruled out)\b", re.I)
_COMPARISON = re.compile(r"\b(?:while|whereas|unlike|compared (?:with|to)|sibling)\b", re.I)
_SENTENCE = re.compile(r"[;\n]+|(?<=[.!?])\s+")
_HOP = re.compile(r"\b(?:next hop|chain step)\b", re.I)
_ARROW = re.compile(
    r"(?<![\w.`])(?=`?([^\W\d]\w*(?:\.[^\W\d]\w*)+)(?:\([^()\n]*\))?`?\s*(?:->|→)\s*"
    r"`?([^\W\d]\w*(?:\.[^\W\d]\w*)+))"
)


@dataclass(frozen=True)
class TruthItem:
    item: str
    addresses: tuple[Address, ...]
    primary: Address


def _span(symbol: codegraph.Symbol) -> Address:
    return Address(symbol.file, symbol.lineno, symbol.end_lineno)


def _patch_locations(task: Task, workdir: Path) -> list[tuple[Address, int]]:
    """Locate the changed part of each replacement in the starting checkout."""
    locations = []
    for patch in task.meta.get("patch", []):
        old, new = patch["old"], patch["new"]
        file = patch["file"]
        path = workdir / file
        if not path.resolve().is_relative_to(workdir.resolve()) or any(
            part == ".env" or part.startswith(".env.") for part in Path(file).parts
        ):
            raise ValueError(f"Invalid patch path in {task.id}")
        source = path.read_text(encoding="utf-8")
        offset = source.find(new)
        if not new or offset == -1 or source.find(new, offset + len(new)) != -1:
            raise ValueError(f"Expected one mutated patch match in {file} for {task.id}")
        prefix = len(os.path.commonprefix((old, new)))
        suffix = len(os.path.commonprefix((old[prefix:][::-1], new[prefix:][::-1])))
        first = offset + prefix
        last = max(first, offset + len(new) - suffix - 1)
        start, end = source.count("\n", 0, first) + 1, source.count("\n", 0, last) + 1
        locations.append((Address(file, start, end), source.count("\n", 0, offset) + 1))
    return locations


def _resolve_definition(graph: codegraph.CodeGraph, name: str, file: str | None = None) -> codegraph.Symbol:
    names = (name, f"shop.{name}")
    for qualified in names:
        if (symbol := graph.definition(qualified)) is not None and (file is None or symbol.file == file):
            return symbol
    matches = [symbol for qualified, symbol in graph.symbols.items()
               if qualified.endswith("." + name) and (file is None or symbol.file == file)]
    if len(matches) != 1:
        raise ValueError(f"Cannot locate a unique definition of {name!r}")
    return matches[0]


def _source_lines(address: str, reader: SourceReader) -> tuple[Address, ...]:
    source = reader.read(SourceAddress.parse(address))
    offsets = source.file.offsets
    return tuple(Address(source.file.name, bisect_right(offsets, start), bisect_left(offsets, end))
                 for start, end in source.spans if start < end)


def _knowledge_truth(task: Task, graph: codegraph.CodeGraph) -> tuple[TruthItem, ...]:
    reader = SourceReader(graph.root, graph, strict_lines=True)
    result = []
    for truth in task.meta["truth_items"]:
        values = truth["addresses"]
        lines = _source_lines(values[0], reader)
        if not lines:
            raise ValueError(f"No primary source at {values[0]} for {task.id}")
        result.append(TruthItem(truth["item"], tuple(map(Address, values)), lines[0]))
    return tuple(result)


def truth_items(task: Task, graph: codegraph.CodeGraph) -> tuple[TruthItem, ...]:
    if task.type in SYNTHDOCS_TYPES:
        return _knowledge_truth(task, graph)
    definitions: list[tuple[codegraph.Symbol, Address]] = []
    if task.type == "T2":
        chain = task.meta["chain"]
        entry = _resolve_definition(graph, chain["entry"])
        symbols = [entry, *(_resolve_definition(graph, name, file) for name, file in
                           zip(chain["steps"], chain["files"], strict=True))]
        definitions.extend((symbol, _span(symbol)) for symbol in symbols)
    elif task.type in {"T6", "R6"}:
        changes = _patch_locations(task, graph.root)
        mutations = {meta["function"]: meta for meta in task.meta.get("mutations", [])}
        expected = task.meta.get("violations", list(mutations))
        for name in expected:
            meta = mutations.get(name, {})
            symbol = _resolve_definition(graph, name, meta.get("file"))
            span = _span(symbol)
            change = next((address for address, _ in changes if span.overlaps(address)), None)
            line = meta.get("line")
            primary = change or (Address(span.location, line, line) if line else span)
            definitions.append((symbol, primary))
        if not expected:
            # T6 replacements normally start at the mutated function or class declaration.
            for change, patch_start in changes:
                candidates = [symbol for symbol in graph.symbols.values()
                              if symbol.kind in {"function", "method", "class"} and _span(symbol).overlaps(change)]
                if not candidates:
                    raise ValueError(f"Cannot locate a definition at {change} for {task.id}")
                symbol = min(candidates, key=lambda item: (item.lineno != patch_start,
                                                           item.end_lineno - item.lineno))
                definitions.append((symbol, change))
    return tuple(TruthItem(symbol.id, (_span(symbol), Address.symbol(symbol.id)), primary)
                 for symbol, primary in definitions)


def answer_prose(text: str) -> str:
    markers = list(_AUDIT_MARKER.finditer(text))
    return text[:markers[-1].start()] if markers else text


class CodeItems:
    def __init__(self, task: Task, graph: codegraph.CodeGraph) -> None:
        self.kind = task.type
        self.truth = truth_items(task, graph)
        self.by_name = {item.item: item for item in self.truth}
        self._reader = SourceReader(graph.root, graph, strict_lines=True) if task.type in SYNTHDOCS_TYPES else None
        self._truth_classes = {name for name in self.by_name if name in graph.symbols
                               and graph.symbols[name].kind == "class"}
        self._definitions: dict[str, list[codegraph.Symbol]] = defaultdict(list)
        self._modules: set[str] = set()
        for symbol in graph.symbols.values():
            name = symbol.id.rsplit(".", 1)[-1]
            if symbol.kind in {"function", "method", "class"}:
                self._definitions[name].append(symbol)
            elif symbol.kind == "module":
                self._modules.update((symbol.id, name))
        self._paths: dict[str, list[str]] = defaultdict(list)
        self._files = set(graph.files) | {item.primary.location for item in self.truth}
        for file in sorted(self._files):
            self._paths[Path(file).name].append(file)
        self._aliases: dict[str, set[str]] = defaultdict(set)
        for item in self.truth:
            if task.type in SYNTHDOCS_TYPES and item.item not in graph.symbols:
                continue
            parts = item.item.split(".")
            for start in range(len(parts)):
                self._aliases[".".join(parts[start:])].add(item.item)

    def _path(self, file: str) -> str:
        file = file.removeprefix("./").removeprefix("/work/")
        candidates = self._paths.get(Path(file).name, ())
        matches = [path for path in candidates if path == file or path.endswith("/" + file)]
        return matches[0] if len(matches) == 1 else file

    def _locations(self, addresses: Iterable[Address]) -> tuple[Address, ...]:
        if self._reader is not None:
            result = []
            for address in addresses:
                location = address.location
                if address.start is None and (location.startswith(("sym:", "symbol:", "key:")) or "#" in location):
                    canonical = "sym:" + location[7:] if location.startswith("symbol:") else location
                    try:
                        result.extend(_source_lines(canonical, self._reader))
                    except ValueError:
                        pass
                else:
                    result.append(Address(self._path(location), address.start, address.end))
            return tuple(result)
        return tuple(Address(file, address.start, address.end)
                     for address in addresses if (file := self._path(address.location))
                     and (address.start is not None or file in self._files))

    def _matches(self, name: str, *, final: bool = False) -> set[str]:
        if self.kind == "T7":
            return {name} if name in self.by_name else set()
        if self.kind == "T6":
            parent, _, name = name.rpartition(".")
            if not final and parent and name not in self._aliases:
                return self._aliases.get(parent.rsplit(".", 1)[-1], set()) & self._truth_classes
        elif self.kind == "R6" and final and not _DOTTED_NAME.fullmatch(name):
            return set()
        if name in self.by_name:
            return {name}
        return self._aliases.get(name, set())

    def _mentions(self, text: str, evidence: tuple[Address, ...] = ()) -> set[str]:
        found = set()
        for line in text.splitlines():
            canonical = ([match.rstrip(".") for match in _KNOWLEDGE_ADDRESS.findall(line)]
                         if self.kind in SYNTHDOCS_TYPES else [])
            locations = self._locations((*citations(line), *evidence, *map(Address, canonical)))
            files = {self._path(path) for path in _PYTHON_PATH.findall(line)}
            for name in (*canonical, *_IDENTIFIER.findall(line)):
                matches = self._matches(name)
                if len(matches) > 1:
                    cited = {item for item in matches
                             if any(self.by_name[item].primary.overlaps(loc) for loc in locations)}
                    matches = cited or {item for item in matches if self.by_name[item].primary.location in files}
                if len(matches) == 1:
                    found.update(matches)
            if self.kind in _NUMERIC:
                found.update(item.item for item in self.truth
                             if any(item.primary.overlaps(loc) for loc in locations))
        return found

    def canonical_extra(self, name: str) -> str:
        if self.kind == "T6":
            return name.rsplit(".", 1)[-1]
        if self.kind == "T7":
            return name
        symbol = self._definition(name)
        return symbol.id if symbol is not None else name

    def _named_items(self, names: Iterable[str], *, final: bool = False) -> tuple[set[str], set[str]]:
        truth, extra = set(), set()
        for name in names:
            matches = self._matches(name, final=final)
            if len(matches) == 1:
                truth.update(matches)
            elif final and self.kind == "R6" and not _DOTTED_NAME.fullmatch(name):
                extra.add(name)
            else:
                extra.add(self.canonical_extra(name))
        return truth, extra

    def _prose_findings(self, text: str) -> set[str]:
        names = set()
        sentences = _SENTENCE.split(text)
        for index, sentence in enumerate(sentences):
            phrase = _COMPARISON.split(sentence, maxsplit=1)[0]
            if _NEGATION.search(phrase) or _EXPLORATION.search(phrase):
                continue
            if self.kind in _NUMERIC:
                identifiers = {name for pair in _ARROW.findall(phrase) for name in pair}
                if _HOP.search(phrase):
                    identifiers.update(_IDENTIFIER.findall(phrase))
            elif (_FINDING.search(phrase) or
                  index + 1 < len(sentences) and _FINDING_LABEL.fullmatch(sentences[index + 1])):
                identifiers = set(_IDENTIFIER.findall(phrase))
                if self.kind == "T7":
                    names.update(name for value in _KNOWLEDGE_ADDRESS.findall(phrase) if value.startswith("key:")
                                 and synthdocs_item(name := value.rstrip(".")) and not self._matches(name))
            else:
                continue
            for name in identifiers:
                if name.endswith(".py") or name in self._modules or self._matches(name):
                    continue
                scope, _, leaf = name.rpartition(".")
                symbol = self._definition(name)
                if self.kind in _NUMERIC and ((symbol and symbol.kind in {"function", "method"})
                                               or (symbol is None and scope and leaf.islower())):
                    names.add(self.canonical_extra(name))
                elif self.kind not in _NUMERIC and (symbol is not None or scope in self._modules):
                    names.add(self.canonical_extra(name))
        return names

    def claims(self, claims: Iterable[Claim]) -> tuple[set[str], set[str]]:
        truth, extra = set(), set()
        for claim in claims:
            if claim.verdict in {"dropped", "omitted"}:
                continue
            if self.kind == "T7":
                item_name = synthdocs_item(claim.item)
            else:
                item_name = _DOTTED_NAME.fullmatch(claim.item) or _A_WORD.fullmatch(claim.item)
            if claim.verdict in {"candidate", "invented", "retained", "final"} and item_name:
                matched, others = self._named_items([claim.item])
                truth.update(matched)
                extra.update(others)
                if self.kind == "T8":
                    truth.update(self._mentions(claim.item, claim.evidence))
            else:
                truth.update(self._mentions(claim.item, claim.evidence))
                if claim.verdict != "dependency":
                    extra.update(self._prose_findings(claim.item))
        return truth, extra

    def final(self, text: str) -> tuple[set[str], set[str]]:
        if self.kind in _NUMERIC:
            return self.prose(answer_prose(text))
        if self.kind == "T7":
            return self._named_items(synthdocs_audit_entries(text) or (), final=True)
        pattern = _AUDIT_NAME if self.kind == "T6" else _DOTTED_NAME
        return self._named_items(_audit_entries(text, pattern), final=True)

    def logged_final(self, claims: Iterable[Claim]) -> tuple[set[str], set[str]]:
        if self.kind in _NUMERIC:
            return self.claims(claim for claim in claims if claim.verdict != "final")
        return self._named_items((claim.item for claim in claims), final=True)

    def prose(self, text: str) -> tuple[set[str], set[str]]:
        return self._mentions(text), self._prose_findings(text)

    def _definition(self, name: str) -> codegraph.Symbol | None:
        matches = [symbol for symbol in self._definitions.get(name.rsplit(".", 1)[-1], ())
                   if symbol.id == name or symbol.id.endswith("." + name)]
        return matches[0] if len(matches) == 1 else None

    def unit(self, name: str) -> TruthItem | None:
        if name in self.by_name:
            return self.by_name[name]
        if (symbol := self._definition(name)) is None:
            return None
        return TruthItem(name, (_span(symbol), Address.symbol(symbol.id)), _span(symbol))

    def loaded(self, item: TruthItem, addresses: Iterable[Address]) -> bool:
        addresses = tuple(addresses)
        locations = self._locations(addresses)
        if self.kind in SYNTHDOCS_TYPES:
            return any(item.primary.overlaps(loc) for loc in locations)
        return any(item.primary.overlaps(loc) for loc in locations) or (
            item.addresses[1] in addresses
            and not any(loc.location == item.primary.location for loc in locations)
        )


def trace_grep_addresses(root: Path, args: dict, budgets: Budgets, *, tools_version: int | None = None,
                         all_sources: bool = False, skip_logs: bool = False,
                         omit: tuple[Path, ...] = ()) -> tuple[Address, ...]:
    if tools_version is None:
        result = tools.legacy_grep(root, str(args.get("pattern", "")))
        return source_addresses("grep", result)
    if tools_version == TOOLS_VERSION:
        page = grep_observation(Action("grep", args), root, budgets, all_sources=all_sources,
                                skip_logs=skip_logs, omit=omit)
        return tuple(Address(hit.path, hit.number, hit.number) for _, hit in page.hits)
    return ()


def trace_addresses(trace: Iterable[dict], graph: codegraph.CodeGraph, window: int, *,
                    tools_version: int | None = None, all_sources: bool = False,
                    skip_logs: bool = False, omit: tuple[Path, ...] = ()) -> set[Address]:
    """Replay deterministic tools. Region calls approximate full coverage."""
    addresses: set[Address] = set()
    budgets = Budgets.for_window(window)
    regions = None
    by_file = {sym.file: sym for sym in graph.symbols.values() if sym.kind == "module"}
    for event in trace:
        action = event.get("action")
        args = event.get("args", {})
        if action in {"ask_region", "sweep"}:
            if regions is None:
                regions = partition.regions(graph, cap_tokens=budgets.region_cap)
            addresses.update(_span(by_file[file]) for region in regions
                             if action == "sweep" or region.id == args.get("region")
                             for file in region.files)
        elif action == "read_symbol":
            result = tools.read_symbol(graph, str(args.get("symbol", "")), max_tokens=budgets.obs_max - 100)
            addresses.update(source_addresses(action, result))
        elif action == "grep" and isinstance(args, dict):
            addresses.update(trace_grep_addresses(graph.root, args, budgets, tools_version=tools_version,
                                                  all_sources=all_sources, skip_logs=skip_logs, omit=omit))
    return addresses
