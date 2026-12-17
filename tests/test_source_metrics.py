import json

import pytest

from ases.bench.schema import RunResult, Task, write_jsonl
from ases.cli import main
from ases.core import orchestrator
from ases.core.handoff import Address
from ases.core.source_metrics import hits_evidence
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient


def test_inclusive_overlaps():
    read = (Address("a.py", 3, 8), Address("a.py", 15, 20))
    assert hits_evidence(read, (Address("a.py", 1, 3),))
    assert hits_evidence(read, (Address("a.py", 8, 9),))
    assert hits_evidence(read, (Address("a.py", 17, 17),))
    assert hits_evidence(read, (Address("a.py"),))
    assert not hits_evidence(read, (Address("b.py", 3, 8), Address("a.py", 9, 14)))
    assert not hits_evidence(read, ())


def _run(root, idx, actions, **options):
    task = Task("q", "U2", 0, 0, "Give the answer.")
    client = FakeClient(replies=[json.dumps(action) for action in actions])
    return orchestrator.solve_qa(task, root, idx, llm=client, run_id="r", window=10000, **options)


def _index(root, profile="knowledge"):
    (root / "a.py").write_text("def one():\n    return 1\n\ndef two():\n    return 2\n")
    (root / "b.md").write_text("# Intro\nhello\n# End\nbye\n" + "padding\n" * 3000)
    return orchestrator.build_index(root, llm=None, run_id="r", window=10000, profile=profile)


def test_tree_path_and_region_cost(tmp_path):
    idx = _index(tmp_path)
    tree = idx.knowledge.tree
    names = {idx.knowledge.graph.targets[node.top_units[0]]: node.id for node in tree.nodes.values()
             if node.kind == "region"}
    path = [tree.root, names["b.md"], names["b.md"], names["a.py"]]
    outcome = _run(tmp_path, idx, [
        *({"action": "expand", "node": key} for key in path),
        {"action": "read", "address": "sym:a.two"},
        {"action": "answer", "value": "2", "derivation": "a.py:L5-5"},
    ])
    steps = outcome.meta["trace"]
    visits = [step["expansion"] for step in steps if "expansion" in step]
    assert [v["node"] for v in visits] == path
    assert [v["depth"] for v in visits] == [1, 2, 2, 2]
    assert [v["used"] for v in visits] == [True, False, False, True]
    stats = outcome.meta["source_metrics"]
    assert stats["expansions"] == stats["location_cost"] == 4 and stats["max_depth"] == 2
    assert stats["unused_expansions"] == 2 and stats["unused_expansion_rate"] == .5
    assert stats["retrieval_hits"] == 1


@pytest.mark.parametrize("protocol", ["v1", "v2"])
def test_flat_map_cost_repeats_and_weighted_tokens(tmp_path, protocol):
    idx = _index(tmp_path, "code")
    actions = [{"action": "read_symbol", "symbol": "a." + name} for name in ("one", "two", "two", "two")]
    actions.extend([{"action": "read_symbol", "symbol": "unknown"},
                    {"action": "answer", "value": "answer", "evidence": ["a.py:5"]}])
    result = _run(tmp_path, idx, actions, protocol=protocol)
    stats = result.meta["source_metrics"]
    reads = [s["retrieval"] for s in result.meta["trace"] if "retrieval" in s]
    assert [r["hit"] for r in reads] == [False, True, True, True]
    assert stats["expansions"] == stats["retrievals"] == 4
    assert stats["max_depth"] == 1 and stats["location_cost"] == 2
    assert stats["retrieval_hit_rate"] == .75 and stats["repeat_retrievals"] == 2
    assert stats["wasted_tokens"] == reads[0]["tokens"] > 0
    assert stats["wasted_token_share"] == reads[0]["tokens"] / sum(r["tokens"] for r in reads)


def test_paginated_heading_and_flat_knowledge(tmp_path):
    idx = _index(tmp_path)
    result = _run(tmp_path, idx, [
        {"action": "read", "address": "b.md", "page": 1},
        {"action": "read", "address": "b.md", "page": 2},
        {"action": "answer", "value": "See b.md#intro"},
    ], techniques=Techniques(global_view="off"))
    assert [s["retrieval"]["hit"] for s in result.meta["trace"][:-1]] == [True, False]
    stats = result.meta["source_metrics"]
    assert stats["max_depth"] == 1 and stats["repeat_retrievals"] == 1
    assert stats["retrieval_hit_rate"] == .5 and stats["location_cost"] == 1


def test_no_evidence_and_disabled(tmp_path, monkeypatch):
    idx = _index(tmp_path)
    actions = [{"action": "expand", "node": idx.knowledge.tree.root},
               {"action": "read", "address": "a.py:L1-3"},
               {"action": "answer", "value": "No evidence."}]
    result = _run(tmp_path, idx, actions)
    stats = result.meta["source_metrics"]
    assert stats["location_cost"] is None and stats["unused_expansion_rate"] == 1
    assert stats["retrieval_hit_rate"] == 0 and stats["wasted_token_share"] == 1
    monkeypatch.setenv("ASES_SOURCE_METRICS", "off")
    unmeasured = _run(tmp_path, idx, actions)
    assert unmeasured.answer_text == result.answer_text
    assert "source_metrics" not in unmeasured.meta
    assert all(not {"expansion", "retrieval"} & step.keys() for step in unmeasured.meta["trace"])


def test_fidelity_recomputes_old_reads_without_using_truth_or_imputing_zero(tmp_path):
    task = Task("q", "T6", 0, 0, "Find violations.", meta={"violations": ["a.one"]})
    run = "C-q-r0"
    root = tmp_path / "work" / run
    root.mkdir(parents=True)
    _index(root)
    write_jsonl(tmp_path / "tasks.jsonl", [task])
    (tmp_path / "exp.json").write_text(json.dumps({"tasks": "tasks.jsonl", "small_window": 10000}))
    reads = [{"action": "read_symbol", "args": {"symbol": "a." + name}} for name in ("one", "two", "two")]
    write_jsonl(tmp_path / "results.jsonl", [
        RunResult("q", "C", run, False, "ANSWER=a.two", meta={"trace": reads}),
        RunResult("q", "C", "C-q-r1", False, "ANSWER=a.two"),
        RunResult("q", "C1", "C1-q-r0", False, "ANSWER=a.one", meta={"trace": []}),
        RunResult("q", "B0", "B0-q-r0", True, "ANSWER=a.one"),
    ])

    def render():
        assert main(["fidelity", "--exp", str(tmp_path)]) == 0
        return tuple((tmp_path / name).read_bytes() for name in ("fidelity.json", "fidelity.md"))

    raw, md = render()
    assert (raw, md) == render()
    report = json.loads(raw)
    runs = report["runs"]
    metrics = runs[run]["source_metrics"]
    assert metrics["retrieval_hits"] == 2 and metrics["repeat_retrievals"] == 1
    assert metrics["location_cost"] == 2 and metrics["retrieval_hit_rate"] == 2 / 3
    assert runs["C-q-r1"]["source_metrics"]["retrievals"] is None
    assert runs["C1-q-r0"]["source_metrics"]["retrievals"] == 0
    assert runs["C1-q-r0"]["source_metrics"]["retrieval_hit_rate"] is None
    assert report["groups"]["C"]["source_metrics"]["retrievals_known_runs"] == 1
    assert report["groups"]["B0"]["source_metrics"]["expansions"] is None
    assert "导航与原文取回" in md.decode() and "66.7%" in md.decode()


def test_verified_claim_counts_only_for_final_selection(tmp_path):
    idx = _index(tmp_path)
    result = _run(tmp_path, idx, [
        {"action": "board", "op": "note", "text": "First", "item": "result", "addresses": ["a.py:L2-2"]},
        {"action": "read", "address": "a.py:L2-2"},
        {"action": "board", "op": "verify", "id": "c000001", "reason": "checked"},
        {"action": "board", "op": "note", "text": "Other", "item": "other", "addresses": ["a.py:L5-5"]},
        {"action": "read", "address": "a.py:L5-5"},
        {"action": "board", "op": "verify", "id": "c000002", "reason": "checked"},
        {"action": "answer", "value": ["result"]},
    ], protocol="v2")
    assert [s["retrieval"]["hit"] for s in result.meta["trace"] if "retrieval" in s] == [True, False]


def test_flat_map_region_expansion_is_independent_of_retrieval(tmp_path):
    idx = _index(tmp_path, "code")
    region = idx.regions[0].id
    result = _run(tmp_path, idx, [
        {"action": "ask_region", "region": region, "question": "Look up one"},
        {"answer": "one", "evidence": ["a.py:2"]},
        {"action": "answer", "value": "one", "evidence": ["a.py:2"]},
    ])
    assert result.meta["trace"][0]["expansion"] == {"node": region, "depth": 1, "kind": "region", "used": True}
    stats = result.meta["source_metrics"]
    assert stats["expansions"] == stats["location_cost"] == 1 and stats["retrievals"] == 0


def test_bench_pairs_ignore_unmatched_source_counts():
    from ases.bench.report import paired_comparisons

    tasks = [Task(name, "T2", 0, 0, "question") for name in ("shared", "unmatched")]
    rows = [RunResult(task.id, "C", task.id, True,
                      meta={"source_metrics": {"retrievals": 2, "retrieval_hits": 1}}) for task in tasks]
    rows.append(RunResult("shared", "B", "other", False))
    [pair] = paired_comparisons(tasks, rows, scopes=["Overall"], n_boot=10)
    assert pair.source_metrics["C"]["retrievals"] == 2
    assert pair.source_metrics["C"]["retrieval_hit_rate"] == .5
    assert "B" not in pair.source_metrics
