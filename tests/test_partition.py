from collections import Counter
from pathlib import Path
from random import Random
from time import perf_counter

import pytest

from ases.bench.synth.generator import generate
from ases.index.codegraph import CodeGraph, Symbol, build
from ases.index.partition import Region, region_of, regions


def _regions_reference(graph: CodeGraph, cap_tokens: int = 5500) -> list[Region]:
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


def test_coupled_files_cluster_within_cap_and_oversized_file_is_alone(tmp_path):
    sources = {
        "a.py": '"""Unrelated."""\n',
        "b.py": "from z import tax, RATE\ndef quote(amount):\n    return tax(amount) + RATE\n",
        "z.py": "RATE = 4\ndef tax(amount):\n    return amount * RATE\n",
        "huge.py": "# Large source line" * 80 + "\n",
    }
    for file, source in sources.items():
        (tmp_path / file).write_text(source, encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    cap = graph.files["b.py"] + graph.files["z.py"]
    partition = regions(graph, cap_tokens=cap)
    assert regions(graph, cap_tokens=cap) == partition
    assert sorted(file for r in partition for file in r.files) == sorted(sources)
    assert [r.id for r in partition] == [f"r{i}" for i in range(len(partition))]
    assert [r.files[0] for r in partition] == sorted(r.files[0] for r in partition)
    assert region_of(partition, "b.py") == region_of(partition, "z.py")
    for r in partition:
        assert r.tokens == sum(graph.files[file] for file in r.files)
        if r.oversized:
            assert r.files == ["huge.py"] and r.tokens > cap
        else:
            assert r.tokens <= cap


@pytest.mark.parametrize(("target", "cap"), ((42_000, 5000), (180_000, 60_000)))
def test_heap_matches_reference_on_generated_graph(tmp_path: Path, target: int, cap: int) -> None:
    generate(1001, target, tmp_path)
    graph = build(tmp_path)
    assert regions(graph, cap) == _regions_reference(graph, cap)


def _random_graph(rng: Random, count: int) -> CodeGraph:
    graph = CodeGraph(Path("."))
    for i in rng.sample(range(count), count):
        name = f"m{i:04d}"
        path = name + ".py"
        graph.files[path] = rng.randint(0, 120)
        for sym in (name, f"{name}.symbol"):
            graph.symbols[sym] = Symbol(sym, "function", path, 1, 1, "", "", 1)
    keys = list(graph.symbols)
    for edges in (graph.imports, graph.calls, graph.const_reads):
        for key in keys:
            edges[key] = set(rng.sample(keys, rng.randrange(min(7, len(keys)) + 1)))
            edges[key].add("missing")
    return graph


def test_heap_matches_reference_on_random_weighted_graphs() -> None:
    for seed in range(80):
        rng = Random(seed)
        graph = _random_graph(rng, rng.randint(0, 50))
        for cap in (1, 60, 121, 400, 5000):
            assert regions(graph, cap) == _regions_reference(graph, cap), (seed, cap)


def test_partition_5000_files_under_five_seconds() -> None:
    graph = _random_graph(Random(23), 5000)
    started = perf_counter()
    result = regions(graph, cap_tokens=5500)
    assert perf_counter() - started < 5
    assert sum(len(region.files) for region in result) == 5000
