"""Partition related files under a code token budget."""

from dataclasses import dataclass
from heapq import heapify, heappop, heappush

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
    neighbors: dict[str, dict[str, int]] = {p: {} for p in graph.files}
    for edges in (graph.imports, graph.calls, graph.const_reads):
        for src, targets in edges.items():
            for target in targets:
                if src not in graph.symbols or target not in graph.symbols:
                    continue
                a, b = graph.symbols[src].file, graph.symbols[target].file
                if a != b and sizes[a] + sizes[b] <= cap_tokens:
                    weight = neighbors[a].get(b, 0) + 1
                    neighbors[a][b] = neighbors[b][a] = weight
    heap = [(-weight, (a, b)) for a, edges in neighbors.items()
            for b, weight in edges.items() if a < b]
    heapify(heap)
    while heap:
        neg_weight, (a, b) = heappop(heap)
        if a not in neighbors or neighbors[a].get(b) != -neg_weight:
            continue
        del neighbors[a][b], neighbors[b][a]
        if sizes[a] + sizes[b] > cap_tokens:
            continue
        clusters[a].extend(clusters.pop(b))
        sizes[a] += sizes.pop(b)
        for other, weight in neighbors.pop(b).items():
            del neighbors[other][b]
            # Either cluster can only grow. A discarded edge can never affect a later merge.
            if sizes[a] + sizes[other] > cap_tokens:
                if neighbors[a].pop(other, None) is not None:
                    del neighbors[other][a]
                continue
            weight += neighbors[a].get(other, 0)
            neighbors[a][other] = neighbors[other][a] = weight
            edge = (a, other) if a < other else (other, a)
            heappush(heap, (-weight, edge))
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
