"""Partition related files under a code token budget."""

from collections import Counter
from dataclasses import dataclass

from ases.index.codegraph import CodeGraph


@dataclass
class Region:
    id: str
    files: list[str]
    tokens: int
    oversized: bool = False


def regions(graph: CodeGraph, cap_tokens: int = 5500) -> list[Region]:
    if cap_tokens < 1:
        raise ValueError("cap_tokens must be positive")
    clusters = {p: [p] for p in graph.files}
    sizes = graph.files.copy()
    weights: Counter[tuple[str, str]] = Counter()
    for edges in (graph.imports, graph.calls, graph.const_reads):
        for src, targets in edges.items():
            for target in targets:
                if src not in graph.symbols or target not in graph.symbols:
                    continue
                a, b = sorted((graph.symbols[src].file, graph.symbols[target].file))
                if a != b:
                    weights[a, b] += 1
    while weights:
        feasible = (edge for edge in weights if sizes[edge[0]] + sizes[edge[1]] <= cap_tokens)
        pair = min(feasible, key=lambda edge: (-weights[edge], edge), default=None)
        if pair is None:
            break
        a, b = pair
        clusters[a].extend(clusters.pop(b))
        sizes[a] += sizes.pop(b)
        del weights[pair]
        for edge in list(weights):
            if b in edge:
                other = edge[0] if edge[1] == b else edge[1]
                weights[tuple(sorted((a, other)))] += weights.pop(edge)
    bins: list[Region] = []
    for key in sorted(clusters, key=lambda k: (-sizes[k], k)):
        size = sizes[key]
        target = next((r for r in bins if r.tokens + size <= cap_tokens), None)
        if target is None:
            target = Region("", [], 0, size > cap_tokens)
            bins.append(target)
        target.files.extend(clusters[key])
        target.tokens += size
    for region in bins:
        region.files.sort()
    bins.sort(key=lambda r: r.files[0])
    for i, region in enumerate(bins):
        region.id = f"r{i}"
    return bins


def region_of(regions: list[Region], relpath: str) -> str:
    for region in regions:
        if relpath in region.files:
            return region.id
    raise KeyError(relpath)
