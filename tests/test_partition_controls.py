import json
from dataclasses import replace
from random import Random

import pytest

from ases import cli
from ases.bench import cli_run, partition_audit
from ases.bench.schema import Task, write_jsonl
from ases.core import orchestrator, partition_controls, tools
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index import codegraph, partition
from ases.knowledge.view import with_regions


def _action(action, **args):
    return json.dumps({"action": action, "args": args})


@pytest.mark.parametrize("mode", partition.CONTROL_MODES)
def test_edge_blind_stable_complete_packing_with_oversize_and_empty_files(mode):
    rng = Random(45)
    for count in (0, 1, 2, 17, 256):
        files = {f"module/{i}.py": rng.randrange(15) for i in range(count)}
        regions = partition.control_regions(files, 10, mode)
        assert partition.control_regions(dict(reversed(files.items())), 10, mode) == regions
        assert sorted(name for r in regions for name in r.files) == sorted(files)
        for index, region in enumerate(regions):
            assert region.id == f"r{index}"
            assert region.files == sorted(region.files)
            assert region.tokens == sum(files[name] for name in region.files)
            assert region.oversized == (region.tokens > 10)
            assert not region.oversized or len(region.files) == 1
    with pytest.raises(ValueError):
        partition.control_regions({}, 0, mode)


def test_directory_random_and_weighted_cut_metrics(tmp_path):
    files = dict.fromkeys("abcdefghijkl", 1)
    path = partition.control_regions(files, 2, "directory")
    random = partition.control_regions(files, 2, "random")
    assert [r.files for r in path] == [list(pair) for pair in ("ab", "cd", "ef", "gh", "ij", "kl")]
    assert path != random
    graph = codegraph.CodeGraph(tmp_path, files=files)
    assert partition_controls.metrics(graph, random, "random")["cut_ratio"] is None
    graph.file_edges = lambda: iter([("a", "a", 30), ("b", "a", 7), ("a", "c", 2), ("c", "a", 1)])
    assert partition_controls.metrics(graph, path, "directory")["cut_ratio"] == 0.3
    with pytest.raises(ValueError, match="exactly once"):
        partition_controls.metrics(graph, path[:-1], "directory")


def _index(root, profile):
    for name in "abcdef":
        (root / f"{name}.py").write_text(f"def {name}():\n    return 123\n", encoding="utf-8")
    if profile == "knowledge":
        (root / "policy.md").write_text("# Purchase policy\nCurrent.", encoding="utf-8")
    idx = orchestrator.build_index(root, llm=None, run_id="build", window=10000, profile=profile)
    cap = 2 * idx.graph.files["a.py"]
    knowledge = with_regions(replace(idx.knowledge, region_cap=cap), idx.regions) if idx.knowledge else None
    return replace(idx, budgets=replace(idx.budgets, region_cap=cap), knowledge=knowledge)


@pytest.mark.parametrize("profile", ["knowledge", "code"])
@pytest.mark.parametrize("mode", partition.CONTROL_MODES)
@pytest.mark.parametrize("kind", ["T2", "U1"])
def test_selected_directory_reaches_real_expert_without_mutating_base(tmp_path, profile, mode, kind):
    idx = _index(tmp_path, profile)
    assert len(idx.regions) == 1
    planned = partition_controls.place(idx, mode)
    assert len(planned.regions) >= 3
    if planned.knowledge:
        assert planned.knowledge.regions is planned.regions
        assert "policy.md" in {p for r in planned.regions for p in r.files}
        assert planned.repo_map == planned.knowledge.tree.render(planned.budgets.map_max)
    region = planned.regions[0]
    final = _action("answer", value=123) if kind == "T2" else _action("done", summary="Checked")
    client = FakeClient([_action("ask_region", region=region.id, question="Which files?"),
                         '{"claims":[]}', final])
    counts = []
    result = orchestrator.solve(Task("case", kind, 0, 0, "Check a"), tmp_path, llm=client,
                                pi=None, run_id="case", window=10000, index=idx, state_dir=tmp_path / ".ases",
                                run_check=lambda _: tools.TestRun(True, "ok", ""), on_region_count=counts.append,
                                techniques=Techniques(split=mode, protocol="v2"))
    assert len(idx.regions) == 1
    assert counts == [len(planned.regions)] == [result.meta["regions"]]
    assert result.meta["techniques"]["split"] == result.meta["partition"]["mode"] == mode
    assert result.meta["partition"]["files"] == (7 if profile == "knowledge" else 6)
    expert, = [call["messages"][1]["content"] for call in client.calls if call["run_id"] == "case.expert"]
    assert all(path in expert for path in region.files)
    assert all(path not in expert for path in planned.regions[-1].files)


def test_selection_reaches_benchmark_and_cannot_resume_across_modes(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks.jsonl"
    task = Task("edit", "T3", 0, 0, "Change x")
    write_jsonl(tasks, [task])
    seen = []
    monkeypatch.setattr(cli_run, "run_experiment", lambda _, groups, tasks, tech, **kw: seen.append(tech))
    args = ["run", "--tasks", str(tasks), "--groups", "C", "--exp", str(tmp_path), "--split", "random"]
    assert cli.main(args) == 0
    assert seen == [Techniques(split="random")]
    assert not cli_run._same_techniques({"techniques": {"split": "directory"}}, seen[0], ["C"], [task])
    with pytest.raises(SystemExit, match="2"):
        cli.main([*args, "--tech", "split=directory"])


def test_offline_diagnostics_unknown_coverage_not_scored_as_local(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks.jsonl"
    write_jsonl(tasks, [Task("cross", "T2", 0, 0, "chain", meta={"chain": {"files": ["a.py", "b.py"]}}),
                        Task("missing", "T3", 0, 0, "change", meta={"call_sites": [{"file": "gone.py"}]})])
    def checkout(task, root):
        root.mkdir()
        for name in "ab":
            (root / f"{name}.py").write_text(f"import b\n# {'x' * 5000}\n", encoding="utf-8")
        return root

    monkeypatch.setattr(partition_audit, "prepare_workdir", checkout)
    assert cli.main(["partition-audit", "--tasks", str(tasks), "--window", "4000"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["tasks"] == 2
    for summary in output["summary"].values():
        assert summary["evidence_observed"] == 1 and summary["evidence_cross_rate"] == 1
        assert summary["cut_ratio"] == 1
    with pytest.raises(ValueError, match="SynthShop"):
        partition_audit.audit([Task("user", "U2", 0, 0, "user QA")], 10000)
