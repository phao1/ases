"""Assemble regions, optional neighbour context and the hierarchical view."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from ases import tokens
from ases.gateway.client import LLMClient
from ases.index.partition import Region, regions

from .graph import KnowledgeGraph
from .resolve import resolve
from .tree import KnowledgeTree, build_tree, digest, unit_label

_SUMMARY_SYSTEM = ("Summarize the supplied repository source or child outlines for a project map. "
                   "Describe the responsibilities and relationships evidenced by the input in at most 60 words.")


@dataclass
class KnowledgeView:
    graph: KnowledgeGraph
    tree: KnowledgeTree
    regions: list[Region]
    region_cap: int
    halos: dict[str, str]
    halo_tokens: int = 0
    omit: tuple[Path, ...] = ()
    summarize: bool = False
    summary_cache: Path | None = None


def _halos(graph: KnowledgeGraph, directory: list[Region], budget: int) -> dict[str, str]:
    if not budget:
        return {}
    owners = {file: region.id for region in directory for file in region.files}
    neighbors: dict[str, Counter[str]] = defaultdict(Counter)
    for source, target, weight in graph.file_edges():
        a, b = owners[source], owners[target]
        if a != b:
            neighbors[a][target] += weight
            neighbors[b][source] += weight

    relevant: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for source, units in graph.units.items():
        for unit in units:
            for address in unit.refs:
                target = graph.targets.get(address)
                if target is not None and owners[source] != owners[target]:
                    relevant[owners[source], target][address] += 1
                    relevant[owners[target], source][unit.address] += 1

    result = {}
    for region, weights in neighbors.items():
        heading = "### Neighbour context (signatures and headings)\n"
        rows = [heading]
        used = tokens.estimate(heading)
        for target, _ in sorted(weights.items(), key=lambda pair: (-pair[1], pair[0])):
            refs = relevant[region, target]
            units = sorted(graph.units[target],
                           key=lambda unit: (-refs[unit.address], unit.kind == "module", unit.address))
            for unit in units[:3]:
                row = f"- {unit_label(unit)}\n"
                cost = tokens.estimate(row)
                if used + cost <= budget:
                    rows.append(row)
                    used += cost
            if used >= budget:
                break
        if len(rows) > 1:
            result[region] = "".join(rows).rstrip()
    return result


def _summarize(view: KnowledgeView, llm: LLMClient, run_id: str, window: int,
               previous: KnowledgeView | None) -> None:
    output = min(240, window // 5)
    budget = window - output - tokens.estimate(_SUMMARY_SYSTEM) - 32
    if budget < 32:
        raise ValueError("Window too small for knowledge summaries")
    cache = view.summary_cache
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
    tree = view.tree
    for key, node in tree.nodes.items():
        if previous is not None:
            prior = previous.tree.nodes.get(key)
            if prior is not None and prior.content_hash == node.content_hash and key in previous.tree.summaries:
                tree.summaries[key] = previous.tree.summaries[key]
                continue
        path = cache / (digest(_SUMMARY_SYSTEM, window, node.content_hash) + ".txt") if cache is not None else None
        if path is not None and path.is_file():
            tree.summaries[key] = path.read_text(encoding="utf-8")
            continue
        head = tokens.truncate_to(node.outline + "\n\n", budget // 2, marker="")
        remaining = budget - tokens.estimate(head)
        if node.address:
            context = resolve(view.graph.code.root, node.address, max_tokens=remaining,
                              graph=view.graph.code, omit=view.omit)
        else:
            context = tokens.truncate_to("\n".join(tree._detail(tree.nodes[child], header=True) for child in node.children),
                                         remaining, marker="")
        messages = [{"role": "system", "content": _SUMMARY_SYSTEM}, {"role": "user", "content": head + context}]
        reply = llm.chat(messages, run_id=f"{run_id}.index", window=window, max_tokens=output)
        summary = tokens.truncate_to(" ".join(reply.text.split()[:60]), output)
        tree.summaries[key] = summary
        if path is not None:
            with NamedTemporaryFile("w", dir=cache, encoding="utf-8", delete=False) as temp:
                temp.write(summary)
            Path(temp.name).replace(path)


def _regions(graph: KnowledgeGraph, cap: int, previous: KnowledgeView | None) -> list[Region]:
    # Changes to source text can change first-fit ordering even if the existing
    # placement still fits. Keep that placement while its dependencies and cap hold.
    if (previous is not None and previous.region_cap == cap and graph.files.keys() == previous.graph.files.keys()
            and graph.edges == previous.graph.edges and graph.java_packages == previous.graph.java_packages):
        retained = []
        for region in previous.regions:
            size = sum(graph.files[path] for path in region.files)
            if size > cap and len(region.files) > 1:
                break
            retained.append(Region(region.id, region.files, size, size > cap))
        else:
            return retained
    directory = regions(graph, cap_tokens=cap)
    for region in directory:
        region.id = "r" + digest(region.files)[:12]
    return directory


def build_view(graph: KnowledgeGraph, *, region_cap: int, window: int, run_id: str,
               halo_tokens: int = 0, omit: tuple[Path, ...] = (), summaries: bool = False,
               llm: LLMClient | None = None, summary_cache: Path | None = None,
               previous: KnowledgeView | None = None) -> KnowledgeView:
    if halo_tokens < 0:
        raise ValueError("halo_tokens must be nonnegative")
    if summaries and llm is None:
        raise ValueError("Knowledge summaries require an LLM client")
    directory = _regions(graph, region_cap, previous)
    tree = build_tree(graph, directory, previous=previous.tree if previous else None)
    view = KnowledgeView(graph, tree, directory, region_cap, _halos(graph, directory, halo_tokens),
                         halo_tokens=halo_tokens, omit=omit, summarize=summaries, summary_cache=summary_cache)
    if summaries:
        assert llm is not None
        _summarize(view, llm, run_id, window, previous)
    return view


def with_regions(view: KnowledgeView, directory: list[Region]) -> KnowledgeView:
    tree = build_tree(view.graph, directory, previous=view.tree)
    tree.summaries.update((key, value) for key, value in view.tree.summaries.items()
                          if tree.nodes.get(key) is view.tree.nodes[key])
    return replace(view, tree=tree, regions=directory, halos=_halos(view.graph, directory, view.halo_tokens))
