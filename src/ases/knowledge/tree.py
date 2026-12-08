"""Build and navigate bounded outlines over a mixed knowledge graph."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from heapq import nsmallest
from pathlib import PurePosixPath

from ases import tokens
from ases.index.partition import Region, groups

from .address import Address
from .graph import KnowledgeGraph
from .settings import CONFIG_SUFFIXES
from .sources import Unit, has_headings

FANOUT = 12
_CODE_SUFFIXES = {".py", ".pyi", ".pyx", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".java", ".kt", ".go", ".rs", ".c",
                  ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".scala", ".sh", ".sql", ".lua"}
_TOP = 4
Edge = tuple[str, str, int]
Links = tuple[tuple[str, int], ...]


def source_kind(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if has_headings(path):
        return "docs"
    if suffix in CONFIG_SUFFIXES:
        return "config"
    return "code" if suffix in _CODE_SUFFIXES else "other"


def describe(files: Iterable[str], sizes: Mapping[str, int], kinds: Mapping[str, str] | None = None) -> str:
    """Name a group of files by where its content lives and what kind it is, not by its first file."""
    files = sorted(files)
    by_dir: Counter[str] = Counter()
    for file in files:
        parent = PurePosixPath(file).parent.as_posix()
        by_dir["./" if parent == "." else parent + "/"] += max(1, sizes.get(file, 1))
    total = sum(by_dir.values())
    common = PurePosixPath(*_common_parts(files)).as_posix() + "/" if len(files) > 1 and _common_parts(files) else ""
    if len(files) == 1:
        place = files[0]
    elif by_dir.most_common(1)[0][1] >= 0.8 * total:
        place = by_dir.most_common(1)[0][0]
    elif common:
        place = common
    else:
        place = " + ".join(name for name, _ in nsmallest(2, by_dir.items(), key=lambda pair: (-pair[1], pair[0])))
        if len(by_dir) > 2:
            place += f" + {len(by_dir) - 2} more"
    if len(files) == 1:
        kind = kinds.get(files[0]) if kinds else None
        return f"{kind} · {place}" if kind else place
    largest = nsmallest(3, files, key=lambda file: (-sizes.get(file, 1), file))
    names = ", ".join(PurePosixPath(file).stem for file in largest)
    if len(files) > len(largest):
        names += f" +{len(files) - len(largest)}"
    labels = kinds or {}
    specialized = {labels[file] for file in files if file in labels}
    counts = Counter(labels.get(file) or source_kind(file) for file in files)
    ordered = sorted(counts.items(), key=lambda pair: (pair[0] not in specialized, -pair[1], pair[0]))
    mix = ", ".join(f"{count} {kind}" for kind, count in ordered)
    if specialized:
        return f"{len(files)} files ({mix}) · {place} ({names})"
    return f"{place} ({names}) · {len(files)} files ({mix})"


def _common_parts(files: list[str]) -> tuple[str, ...]:
    parts = [PurePosixPath(file).parent.parts for file in files]
    common: list[str] = []
    for level in zip(*parts):
        if len(set(level)) != 1:
            break
        common.append(level[0])
    return tuple(common)


def _secondary(path: str, unit: Unit) -> bool:
    name = unit.address.rpartition(".")[2] if unit.address.startswith("sym:") else ""
    parts = PurePosixPath(path).parts
    return name.startswith("_") or any(part in {"test", "tests"} or part.startswith("test_") for part in parts)


def digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def unit_label(unit: Unit) -> str:
    title = tokens.truncate_to(" ".join(unit.title.split()), 32)
    return f"{unit.address} — {title}" if title else unit.address


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    kind: str
    title: str
    tokens: int
    children: tuple[str, ...]
    top_units: tuple[str, ...]
    links: Links
    content_hash: str
    header: str
    outline: str
    address: str = ""


@dataclass
class KnowledgeTree:
    root: str
    nodes: dict[str, Node]
    summaries: dict[str, str] = field(default_factory=dict)

    def render(self, budget: int) -> str:
        root = self.nodes[self.root]
        heading = f"Knowledge map · {root.header}\nExpand {root.id} to browse the tree."
        children = [self.nodes[key] for key in root.children]
        root_details = self._detail(root)
        for rows in ([root_details, *(self._detail(node, header=True) for node in children)],
                     [root_details, *(node.header for node in children)], [node.header for node in children]):
            result = "\n".join([heading, *(row for row in rows if row)])
            if tokens.estimate(result) <= budget:
                return result
        retained = [tokens.truncate_to(heading, budget, marker="")]
        remaining = budget - tokens.estimate(retained[0])
        for node in children:
            remaining -= tokens.estimate("\n" + node.header)
            if remaining < 0:
                break
            retained.append(node.header)
        return "\n".join(retained)

    def _detail(self, node: Node, *, header: bool = False) -> str:
        outline = node.outline if header else node.outline.partition("\n")[2]
        return "\n".join(part for part in (outline, self.summaries.get(node.id, "")) if part)

    def expand(self, node_id: str, *, page: int = 1, max_tokens: int = 1500) -> str:
        node = self.nodes.get(node_id)
        if node is None:
            return tokens.truncate_to(f"Unknown node. Start with {self.root}.", max_tokens)
        if not node.children:
            text = f"{node.header}\nUse read with {node.address}." if node.address else f"{node.header}\nNo children."
            return tokens.truncate_to(text, max_tokens)
        frame = f"Children of {node.id} (page {FANOUT}/{FANOUT})\n\nNext page: expand with page={FANOUT}."
        budget = max_tokens - tokens.estimate(frame)
        if budget < 1:
            return tokens.truncate_to("Expand budget too small for pagination.", max_tokens)

        pages: list[list[str]] = [[]]
        used = 0
        for child_id in node.children:
            child = self.nodes[child_id]
            choices = (self._detail(child, header=True), child.outline, child.header,
                       f"{child.id} {child.address}".rstrip(), child.id)
            row = next((value for value in choices if tokens.estimate(value + "\n") <= budget), child.id)
            cost = tokens.estimate(row + "\n")
            if used + cost > budget and pages[-1]:
                pages.append([])
                used = 0
            pages[-1].append(row)
            used += cost
        if type(page) is not int or not 1 <= page <= len(pages):
            return tokens.truncate_to(f"Page must be an integer between 1 and {len(pages)}.", max_tokens)
        hint = f"\n\nNext page: expand with page={page + 1}." if page < len(pages) else ""
        result = f"Children of {node.id} (page {page}/{len(pages)})\n" + "\n".join(pages[page - 1]) + hint
        return tokens.truncate_to(result, max_tokens)

    def to_data(self) -> dict:
        return {"root": self.root, "nodes": {key: asdict(node) for key, node in self.nodes.items()},
                "summaries": self.summaries}

    @classmethod
    def from_data(cls, data: dict) -> KnowledgeTree:
        nodes = {}
        for key, row in data["nodes"].items():
            nodes[key] = Node(**{**row, "children": tuple(row["children"]), "top_units": tuple(row["top_units"]),
                                 "links": tuple(tuple(link) for link in row["links"])})
        return cls(data["root"], nodes, data["summaries"])


def _collapse(edges: Iterable[Edge], parents: dict[str, str]) -> dict[str, Counter[str]]:
    result: dict[str, Counter[str]] = defaultdict(Counter)
    for source, target, weight in edges:
        a, b = parents[source], parents[target]
        if a != b:
            result[a][b] += weight
    return result


def _top_links(weights: Mapping[str, int]) -> Links:
    return tuple(nsmallest(_TOP, weights.items(), key=lambda pair: (-pair[1], pair[0])))


class _Builder:
    def __init__(self, graph: KnowledgeGraph, previous: KnowledgeTree | None) -> None:
        self.graph = graph
        self.previous = previous.nodes if previous else {}
        self.nodes: dict[str, Node] = {}
        ranks = graph.pagerank()
        unit_refs = Counter(ref for units in graph.units.values() for unit in units for ref in unit.refs)
        self.units = {unit.address: unit for units in graph.units.values() for unit in units}
        self.file_of = {unit.address: path for path, units in graph.units.items() for unit in units}
        # Previews should show what a node is about: public definitions and headings before
        # module stubs, private helpers and test scaffolding, then by references and file rank.
        self.rank = {unit.address: (unit.kind == "module", _secondary(path, unit), -unit_refs[unit.address],
                                    -ranks[path], unit.address)
                     for path, units in graph.units.items() for unit in units}

    def node(self, kind: str, title: str, size: int, *, children: list[Node] | None = None,
             links: Links = (), address: str = "", source_hash: str = "", identity: object = None) -> Node:
        children = children or []
        child_ids = tuple(child.id for child in children)
        level = 1 + max((int(child.id.partition(".")[0][1:]) for child in children), default=-1)
        key = "root" if kind == "root" else digest(kind, address or identity or child_ids)[:16]
        node_id = f"n{level}.{key}"
        if address:
            previews = (address,)
        else:
            previews = tuple(nsmallest(_TOP, (unit for child in children for unit in child.top_units),
                                       key=self.rank.__getitem__))
        content_hash = digest(node_id, title, size, previews, links, source_hash,
                              [child.content_hash for child in children])
        cached = self.previous.get(node_id)
        if cached is not None and cached.content_hash == content_hash:
            self.nodes[node_id] = cached
            return cached
        label = tokens.truncate_to(" ".join(title.split()), 40)
        header = f"{node_id} · {label} ({size:,} tokens)" + (f" · {address}" if address else "")
        rows = [header]
        if previews and not address:
            rows.extend(f"  {unit_label(self.units[unit])}" for unit in previews)
        if links:
            rows.append("  Links: " + ", ".join(f"{target} ({weight})" for target, weight in links))
        node = Node(node_id, kind, title, size, child_ids, previews, links, content_hash, header, "\n".join(rows), address)
        self.nodes[node_id] = node
        return node

    def unit_groups(self, children: list[Node]) -> list[Node]:
        if len(children) <= FANOUT:
            return children
        groups = [(child, (child.address,)) for child in children]
        while len(groups) > FANOUT:
            parents = []
            for start in range(0, len(groups), FANOUT):
                batch = groups[start:start + FANOUT]
                nodes = [child for child, _ in batch]
                addresses = tuple(unit for _, units in batch for unit in units)
                inside = set(addresses)
                links = Counter(ref for unit in addresses for ref in self.units[unit].refs if ref not in inside)
                title = describe({self.file_of[unit] for unit in addresses}, self.graph.files, self.graph.kinds)
                parent = self.node("unit_group", title, sum(child.tokens for child in nodes),
                                   children=nodes, links=_top_links(links))
                parents.append((parent, addresses))
            groups = parents
        return [node for node, _ in groups]


def build_tree(graph: KnowledgeGraph, regions: list[Region], *, previous: KnowledgeTree | None = None) -> KnowledgeTree:
    builder = _Builder(graph, previous)
    membership = {file: region.files[0] for region in regions for file in region.files}
    edges = _collapse(graph.file_edges(), membership)
    nodes: dict[str, Node] = {}
    files_of: dict[str, list[str]] = {region.files[0]: list(region.files) for region in regions}
    titles = {key: describe(files, graph.files, graph.kinds) for key, files in files_of.items()}

    def links(key: str) -> Links:
        return _top_links({titles[target]: weight for target, weight in edges.get(key, {}).items()})

    for region in regions:
        children = [builder.node("unit", unit.title, unit.tokens, address=unit.address,
                                 source_hash=unit.source_hash,
                                 links=_top_links(Counter(ref for ref in unit.refs if ref != unit.address)))
                    for path in region.files for unit in graph.units[path]]
        file = region.files[0]
        title = f"{region.id} · {titles[file]}"
        nodes[file] = builder.node("region", title, region.tokens,
                                   children=builder.unit_groups(children),
                                   links=links(file), identity=region.id,
                                   source_hash=digest([graph.hashes[path] for path in region.files]))

    while len(nodes) > FANOUT:
        weights = [(src, dst, weight) for src, targets in edges.items() for dst, weight in targets.items()]
        batches = groups(dict.fromkeys(nodes, 1), weights, FANOUT)
        membership = {child: batch.files[0] for batch in batches for child in batch.files}
        edges = _collapse(weights, membership)
        files_of = {batch.files[0]: [file for child in batch.files for file in files_of[child]] for batch in batches}
        titles = {key: describe(files, graph.files, graph.kinds) for key, files in files_of.items()}
        parents = {}
        for batch in batches:
            key = batch.files[0]
            children = [nodes[child] for child in batch.files]
            parents[key] = builder.node("cluster", titles[key], sum(child.tokens for child in children),
                                        children=children, links=links(key))
        nodes = parents
    root = builder.node("root", "Repository", sum(graph.files.values()), children=list(nodes.values()))
    return KnowledgeTree(root.id, builder.nodes)
