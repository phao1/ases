"""Task-local ordering for an existing knowledge tree. Only map and expand use this view."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from math import log
from typing import TYPE_CHECKING

from ases import tokens
from ases.core.question_split import search_terms
from ases.knowledge.tree import KnowledgeTree, Node, unit_label

if TYPE_CHECKING:
    from ases.core.orchestrator import Index


@dataclass(frozen=True)
class Navigation:
    tree: KnowledgeTree
    repo_map: str
    matched_units: int
    changed_nodes: int
    map_changed: bool

    def record(self, meta: dict) -> None:
        meta["map_tokens"] = tokens.estimate(self.repo_map)
        meta["query_navigation"] = {"matched_units": self.matched_units, "changed_nodes": self.changed_nodes,
                                    "map_changed": self.map_changed}


def _scores(tree: KnowledgeTree, prompt: str) -> dict[str, float]:
    """Binary IDF. Count each term once per unit, never scan repository bodies."""
    query = {term for term in search_terms(prompt) if len(term) >= 2 and not term.isdecimal()}
    if not query:
        return {}
    hits: dict[str, list[str]] = {}
    frequency: Counter[str] = Counter()
    count = 0
    for node in tree.nodes.values():
        if not node.address:
            continue
        count += 1
        words = query.intersection(search_terms(node.address + " " + node.title))
        if words:
            hits[node.address] = sorted(words)
            frequency.update(words)
    # Ubiquitous terms (e.g. py, def) cannot distinguish a branch of the tree.
    weights = {word: log((count + 1) / (n + 1)) for word, n in frequency.items()}
    scores = {address: sum(weights[w] for w in words) for address, words in hits.items()}
    return {address: score for address, score in scores.items() if score > 0}


def prioritize(index: Index, prompt: str) -> Navigation:
    """Promote up to two descendant addresses, preserving the remaining static landmarks."""
    view = index.knowledge
    if view is None:
        raise ValueError("Query navigation requires a knowledge index")
    tree = view.tree
    scores = _scores(tree, prompt)
    if not scores:
        return Navigation(tree, index.repo_map, 0, 0, False)
    units = {unit.address: unit for entries in view.graph.units.values() for unit in entries}
    changes: dict[str, Node] = {}

    def visit(key: str) -> tuple[str, ...]:
        node = tree.nodes[key]
        if not node.children:
            return (node.address,) if node.address in scores else ()
        ranked = [(child, visit(child)) for child in node.children]
        # Use the best descendant, so a large unrelated subtree cannot win just by size.
        ranked.sort(key=lambda pair: -scores[pair[1][0]] if pair[1] else 0)
        best = tuple(sorted((addr for _, matches in ranked for addr in matches),
                            key=lambda addr: (-scores[addr], addr))[:2])
        if not best:
            return ()
        children = tuple(child for child, _ in ranked)
        previews = tuple(dict.fromkeys((*best, *node.top_units)))[:len(node.top_units)]
        if children != node.children or previews != node.top_units:
            rows = [node.header, *(f"  {unit_label(units[addr])}" for addr in previews)]
            if node.links:
                rows.append("  Links: " + ", ".join(f"{name} ({n})" for name, n in node.links))
            changes[key] = replace(node, children=children, top_units=previews, outline="\n".join(rows))
        return best

    visit(tree.root)
    # Never feed transformed nodes back into the persistent or incremental tree.
    ordered = replace(tree, nodes={**tree.nodes, **changes}) if changes else tree
    rendered = ordered.render(index.budgets.map_max)
    return Navigation(ordered, rendered, len(scores), len(changes), rendered != index.repo_map)
