"""Partition a weighted file graph under a token budget."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from typing import Protocol


@dataclass
class Region:
    id: str
    files: list[str]
    tokens: int
    oversized: bool = False


class FileGraph(Protocol):
    @property
    def files(self) -> Mapping[str, int]: ...

    def file_edges(self) -> Iterable[tuple[str, str, int]]: ...


def groups(files: Mapping[str, int], edges: Iterable[tuple[str, str, int]],
           cap_tokens: int) -> list[Region]:
    if cap_tokens < 1:
        raise ValueError("cap_tokens must be positive")
    clusters = {p: [p] for p in files}
    sizes = dict(files)
    neighbors: dict[str, dict[str, int]] = {p: {} for p in files}
    for a, b, weight in edges:
        if a != b and weight > 0 and sizes[a] + sizes[b] <= cap_tokens:
            weight += neighbors[a].get(b, 0)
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
    # Each subtree tracks its largest remaining capacity. Descend left first to
    # preserve first-fit order without scanning all existing bins for each file.
    leaves = 1 << max(0, (len(clusters) - 1).bit_length())
    remaining = [-1] * (2 * leaves)
    bins: list[Region] = []
    for key in sorted(clusters, key=lambda k: (-sizes[k], k)):
        size = sizes[key]
        if remaining[1] >= size:
            slot = 1
            while slot < leaves:
                slot *= 2
                if remaining[slot] < size:
                    slot += 1
            target = bins[slot - leaves]
        else:
            slot = leaves + len(bins)
            target = Region("", [], 0, size > cap_tokens)
            bins.append(target)
        target.files.extend(clusters[key])
        target.tokens += size
        remaining[slot] = cap_tokens - target.tokens
        while slot > 1:
            slot //= 2
            remaining[slot] = max(remaining[slot * 2], remaining[slot * 2 + 1])
    for region in bins:
        region.files.sort()
    bins.sort(key=lambda r: r.files[0])
    for i, region in enumerate(bins):
        region.id = f"r{i}"
    return bins


def regions(graph: FileGraph, cap_tokens: int = 5500) -> list[Region]:
    return groups(graph.files, graph.file_edges(), cap_tokens)


def region_of(regions: list[Region], relpath: str) -> str:
    for region in regions:
        if relpath in region.files:
            return region.id
    raise KeyError(relpath)
