from ases.index.codegraph import build
from ases.index.partition import region_of, regions


def test_coupled_files_cluster_within_cap_and_oversized_file_is_alone(tmp_path):
    sources = {
        "a.py": '"""Unrelated."""\n',
        "b.py": "from z import tax, RATE\ndef quote(amount):\n    return tax(amount) + RATE\n",
        "z.py": "RATE = 4\ndef tax(amount):\n    return amount * RATE\n",
        "huge.py": "# Large source line" * 80 + "\n",
    }
    for file, source in sources.items():
        (tmp_path / file).write_text(source)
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
