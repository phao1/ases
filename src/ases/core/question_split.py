"""Question-specific region packing without model calls."""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from math import ceil, log1p
from typing import TYPE_CHECKING

from ases.index.partition import Region, groups
from ases.knowledge.logs import is_log, summarize_log
from ases.knowledge.sources import read_source, source_path
from ases.knowledge.view import with_regions

if TYPE_CHECKING:
    from ases.core.orchestrator import Index

_CJK = ("\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
        "\uf900-\ufaff\U00020000-\U0002fa1f\U00030000-\U000323af")
_WORD = re.compile(rf"(?P<cjk>[{_CJK}]+)|[^\W{_CJK}]+")
_IDENTIFIER = re.compile(r"_+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def search_terms(text: str) -> Iterator[str]:
    for match in _WORD.finditer(text):
        word = match[0]
        if match["cjk"]:
            if len(word) == 1:
                yield word
            else:
                yield from (word[i:i + 2] for i in range(len(word) - 1))
        else:
            yield word.casefold()
            for part in _IDENTIFIER.split(word):
                if part and part != word:
                    yield part.casefold()


def _document(idx: Index, name: str) -> str:
    view = idx.knowledge
    path = source_path(idx.graph.root, name, omit=view.omit if view else ())
    if path is None:
        return name
    if view is not None and is_log(name):
        try:
            return name + "\n" + summarize_log(path).text
        except ValueError:
            return name
    return name + "\n" + (read_source(path, max_bytes=None) or "")


def _scores(idx: Index, question: str) -> dict[str, float]:
    query = set(search_terms(question))
    if not query:
        return {}
    graph = idx.knowledge.graph if idx.knowledge is not None else idx.graph
    sizes: dict[str, int] = {}
    frequencies: dict[str, Counter[str]] = {}
    population: Counter[str] = Counter()
    for name in sorted(graph.files):
        size = 0
        matched: Counter[str] = Counter()
        for term in search_terms(_document(idx, name)):
            size += 1
            if term in query:
                matched[term] += 1
        sizes[name] = size
        if matched:
            frequencies[name] = matched
            population.update(matched.keys())
    if not frequencies:
        return {}
    count = len(sizes)
    average = sum(sizes.values()) / count
    idf = {term: log1p((count - hits + 0.5) / (hits + 0.5)) for term, hits in population.items()}
    direct = {}
    for path, matched in frequencies.items():
        length_penalty = 1.2 * (0.25 + 0.75 * sizes[path] / average)
        direct[path] = sum(idf[term] * hits * 2.2 / (hits + length_penalty) for term, hits in matched.items())

    neighbors: dict[str, Counter[str]] = defaultdict(Counter)
    for a, b, weight in graph.file_edges():
        if a != b and weight > 0:
            neighbors[a][b] += weight
            neighbors[b][a] += weight
    scores = direct.copy()
    # Spread a fraction of each lexical score in both directions, once.
    for path, score in direct.items():
        adjacent = neighbors[path]
        total = sum(adjacent.values())
        for other in sorted(adjacent):
            scores[other] = scores.get(other, 0.0) + 0.5 * score * adjacent[other] / total
    return scores


@dataclass(frozen=True, slots=True)
class QuestionSplit:
    index: Index
    moved_files: int
    top_files: tuple[str, ...]


def _pack_relevant(files: dict[str, int], cap: int) -> list[Region]:
    packed = groups(files, (), cap)
    ordinary = sorted((path for path in files if files[path] <= cap), key=lambda path: (-files[path], path))
    oversized = [region for region in packed if region.oversized]
    lower = ceil(sum(files[path] for path in ordinary) / cap)
    # First-fit decreasing meets the size lower bound in many cases. Small
    # candidate sets can also be checked for a tighter feasible arrangement.
    if not 1 < len(ordinary) <= 18 or len(packed) - len(oversized) <= lower:
        return packed
    for count in range(max(1, lower), len(packed) - len(oversized)):
        remaining = [cap] * count
        placed: list[list[str]] = [[] for _ in remaining]
        failed: set[tuple[int, tuple[int, ...]]] = set()

        def place(i: int) -> bool:
            if i == len(ordinary):
                return True
            state = (i, tuple(sorted(remaining)))
            if state in failed:
                return False
            path = ordinary[i]
            size = files[path]
            tried = set()
            for slot, room in enumerate(remaining):
                if room >= size and room not in tried:
                    tried.add(room)
                    remaining[slot] -= size
                    placed[slot].append(path)
                    if place(i + 1):
                        return True
                    placed[slot].pop()
                    remaining[slot] += size
            failed.add(state)
            return False

        if place(0):
            return [*oversized, *(Region("", sorted(paths), cap - room)
                                  for paths, room in zip(placed, remaining, strict=True) if paths)]
    return packed


def split_for_question(idx: Index, question: str) -> QuestionSplit:
    key = hashlib.sha256(question.encode("utf-8")).hexdigest()
    if key in idx.question_splits:
        return idx.question_splits[key]
    scores = _scores(idx, question)
    sizes = idx.knowledge.graph.files if idx.knowledge is not None else idx.graph.files
    ranked = sorted(scores, key=lambda path: (-scores[path], path))
    cutoff = scores[ranked[0]] / 4 if ranked else 0
    relevant = {path: sizes[path] for path in ranked if scores[path] >= cutoff}
    cap = idx.knowledge.region_cap if idx.knowledge is not None else idx.budgets.region_cap
    packed = _pack_relevant(relevant, cap)
    packed.sort(key=lambda region: (-max(scores[path] for path in region.files), region.files))
    for static in idx.regions:
        background = [path for path in static.files if path not in relevant]
        if background:
            size = sum(sizes[path] for path in background)
            packed.append(Region("", background, size, size > cap))
    for i, region in enumerate(packed):
        region.id = f"q{key[:12]}.{i}"
    view = with_regions(idx.knowledge, packed) if idx.knowledge is not None else None
    repo_map = idx.repo_map if view is None else view.tree.render(idx.budgets.map_max)
    result = QuestionSplit(replace(idx, regions=packed, knowledge=view, repo_map=repo_map),
                           len(relevant), tuple(ranked[:10]))
    idx.question_splits[key] = result
    return result
