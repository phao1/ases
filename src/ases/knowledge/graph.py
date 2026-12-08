"""A sparse, directed graph of repository files joined by unit references."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path

from ases import tokens
from ases.index import codegraph

from .address import Address
from .headings import sections
from .references import References
from .settings import CONFIG_SUFFIXES, config_keys
from .sources import (
    CodeSource, ConfigSource, DocumentSource, TextSource, Unit, content_hash, has_headings, read_index_source,
    source_paths,
)


@dataclass
class KnowledgeGraph:
    code: codegraph.CodeGraph
    files: dict[str, int]
    units: dict[str, list[Unit]]
    hashes: dict[str, str]
    edges: dict[str, dict[str, int]]
    targets: dict[str, str]

    @property
    def java_packages(self) -> dict[str, str]:
        return self.code.java_packages

    def file_edges(self) -> Iterator[tuple[str, str, int]]:
        for source, targets in self.edges.items():
            for target, weight in targets.items():
                yield source, target, weight

    def pagerank(self, iterations: int = 30) -> dict[str, float]:
        paths = sorted(self.files)
        if not paths:
            return {}
        outgoing = {path: sorted(self.edges.get(path, {}).items()) for path in paths}
        totals = {path: sum(weight for _, weight in edges) for path, edges in outgoing.items()}
        dangling = [path for path in paths if not totals[path]]
        damping = 0.85
        ranks = dict.fromkeys(paths, 1.0 / len(paths))
        for _ in range(iterations):
            base = (1 - damping + damping * sum(ranks[path] for path in dangling)) / len(paths)
            updated = dict.fromkeys(paths, base)
            for path, edges in outgoing.items():
                if edges:
                    share = damping * ranks[path] / totals[path]
                    for target, weight in edges:
                        updated[target] += share * weight
            ranks = updated
        return ranks

    def to_data(self) -> dict:
        return {"files": self.files, "hashes": self.hashes, "edges": self.edges, "targets": self.targets,
                "units": {path: [[u.address, u.kind, u.title, u.tokens, u.refs, u.source_hash] for u in units]
                          for path, units in self.units.items()}}

    @classmethod
    def from_data(cls, code: codegraph.CodeGraph, data: dict) -> KnowledgeGraph:
        units = {path: [Unit(*unit) for unit in entries] for path, entries in data["units"].items()}
        return cls(code, data["files"], units, data["hashes"], data["edges"], data["targets"])


def build(root: Path, *, paths: Collection[Path] | None = None, omit: tuple[Path, ...] = (),
          include_tests: bool = False) -> KnowledgeGraph:
    root = root.resolve()
    selected = None if paths is None else set(paths)
    sources = {p.relative_to(root): p for p in source_paths(root, omit=omit, include_tests=include_tests)
               if selected is None or p in selected}
    code_paths = [(rel, path) for rel, path in sources.items() if rel.suffix in codegraph.CODE_SUFFIXES]

    def code_sources() -> Iterator[tuple[Path, str]]:
        for rel, path in code_paths:
            if (text := read_index_source(path)) is not None:
                yield rel, text

    code = codegraph.build_sources(root, code_sources, package_root=Path("__init__.py") in sources,
                                   include_tests=include_tests)
    code_adapter = CodeSource(code)
    files: dict[str, int] = {}
    hashes: dict[str, str] = {}
    headings = {}
    configs = {}
    for relative, path in sources.items():
        if (text := read_index_source(path)) is None:
            continue
        name = relative.as_posix()
        files[name] = code.files[name] if name in code.files else tokens.estimate(text)
        hashes[name] = content_hash(text)
        if has_headings(name):
            headings[name] = sections(text, rst=relative.suffix.lower() == ".rst")
        elif relative.suffix.lower() in CONFIG_SUFFIXES:
            configs[name] = config_keys(relative.suffix.lower(), text)

    refs = References(files, code.symbols)
    refs.addresses.update((refs.symbols[name], symbol.file) for name, symbol in code.symbols.items())
    for base, aliases in code.java_overloads.items():
        refs.symbols[aliases[0]] = refs.symbols[base]
    for path, headers in headings.items():
        for header in headers:
            address = str(Address("heading", path, header.path))
            refs.addresses[address] = path
            for alias in header.aliases:
                refs.anchors.setdefault((path, alias), address)
            if len(header.aliases) > 1:
                refs.add_label(header.aliases[-1], address)
            refs.anchors[path, "/".join(header.path)] = address
    for path, config in configs.items():
        refs.addresses.update((str(Address("key", path, keys)), path) for keys in config.locations)

    units = {}
    for relative, path in sources.items():
        name = relative.as_posix()
        if name not in files or (text := read_index_source(path)) is None:
            continue
        if name in code_adapter.by_file:
            entries = code_adapter.units(name, text)
        elif name in headings:
            entries = DocumentSource(refs, headings[name]).units(name, text)
        elif name in configs:
            entries = ConfigSource(refs, configs[name]).units(name, text)
        else:
            entries = TextSource(refs).units(name, text)
        units[name] = entries

    refs.addresses.update((unit.address, path) for path, entries in units.items() for unit in entries)
    edges = {}
    for path, entries in units.items():
        weights: Counter[str] = Counter()
        for unit in entries:
            weights.update(target for ref in unit.refs
                           if (target := refs.addresses.get(ref)) is not None and target != path)
        if weights:
            edges[path] = dict(weights)
    return KnowledgeGraph(code, files, units, hashes, edges, refs.addresses)
