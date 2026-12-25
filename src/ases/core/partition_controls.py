"""Alternative placements applied after loading a static index, never written to the cache."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from ases.index import partition
from ases.knowledge.tree import digest
from ases.knowledge.view import with_regions

if TYPE_CHECKING:
    from ases.core.orchestrator import Index


def place(idx: Index, mode: str) -> Index:
    """Rebuild all views of the region directory without modifying the original index."""
    if mode not in partition.CONTROL_MODES:
        return idx
    if idx.knowledge is None:
        return replace(idx, regions=partition.control_regions(idx.graph.files, idx.budgets.region_cap, mode))
    view = idx.knowledge
    if view.summarize:
        raise ValueError("Partition controls require deterministic outlines without model summaries")
    regions = partition.control_regions(view.graph.files, view.region_cap, mode)
    for region in regions:
        region.id = "r" + digest(region.files)[:12]
    updated = with_regions(view, regions)
    return replace(idx, regions=regions, knowledge=updated, repo_map=updated.tree.render(idx.budgets.map_max))


def metrics(graph: partition.FileGraph, regions: list[partition.Region], mode: str) -> dict:
    """Cross-file edge weights only. The denominator includes both directions and excludes self-loops."""
    owners = {name: region.id for region in regions for name in region.files}
    if owners.keys() != graph.files.keys() or sum(len(region.files) for region in regions) != len(owners):
        raise ValueError("Partition must cover each indexed file exactly once")
    total = cut = 0
    for left, right, weight in graph.file_edges():
        if left != right and weight > 0:
            total += weight
            if owners[left] != owners[right]:
                cut += weight
    return {
        "mode": mode, "seed": partition.RANDOM_SEED if mode == "random" else None,
        "placement": digest([region.files for region in regions]),
        "files": len(owners), "regions": len(regions), "oversized": sum(r.oversized for r in regions),
        "edge_weight": total, "cut_weight": cut, "cut_ratio": cut / total if total else None,
    }
