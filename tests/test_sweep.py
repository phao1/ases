import json
from pathlib import Path
from threading import Barrier, Lock

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator as orch
from ases.core.experts import SWEEP_SYSTEM
from ases.core.sweep import LEAD_SYSTEM, MAX_LEAD_DEPTH, sweep
from ases.gateway.client import ContextOverflow, FakeClient
from ases.index.codegraph import CodeGraph
from ases.index.partition import Region


def _act(action: str, **args) -> str:
    return json.dumps({"action": action, "args": args})


def _task() -> Task:
    return Task("audit", "T6", 0, 0, "Find all audit violations.")


def _index(root: Path, regions: list[Region], *, obs_max: int = 1600) -> orch.Index:
    return orch.Index(CodeGraph(root), "map", regions,
                      orch.Budgets(obs_keep=2, obs_max=obs_max, scratch_max=700,
                                   map_max=3000, region_cap=1000))


def test_compact_directory_and_list_regions_pages(tmp_path: Path) -> None:
    regions = [
        Region(f"r{i}", [f"shop/ext_{i:02d}/module_{j:02d}_with_a_long_label.py" for j in range(20)], 118_000)
        for i in range(30)
    ]
    idx = _index(tmp_path, regions)
    full = ", ".join(f"{r.id}: {' '.join(r.files)}" for r in regions)
    assert orch.region_directory(regions, tokens.estimate(full)) == (full, False)
    summary, compact = orch.region_directory(regions, idx.budgets.map_max // 2)
    assert compact and tokens.estimate(summary) <= 1500
    assert orch.region_directory(regions, 1500) == (summary, True)
    assert len(summary.splitlines()) == len(regions)
    first = summary.splitlines()[0]
    assert first.startswith("r0 (118K tok, 20 files): shop/ext_00/")
    assert 1 <= first.count("module_") <= 6
    small, _ = orch.region_directory(regions, 90)
    n = len(regions) - len(small.splitlines()) + 1
    assert tokens.estimate(small) <= 90 and small.endswith(f"… {n} more regions")
    assert "module_" not in small

    page = orch.list_regions(regions, 1, idx.budgets.obs_max)
    count = int(page.splitlines()[0].rsplit("/", 1)[-1])
    assert count > 1
    covered = []
    for n in range(1, count + 1):
        page = orch.list_regions(regions, n, idx.budgets.obs_max)
        assert tokens.estimate(page) <= idx.budgets.obs_max - 170
        covered.extend(page.splitlines()[1:])
    assert covered == [f"{r.id}: {' '.join(r.files)}" for r in regions]
    assert "integer" in orch.list_regions(regions, count + 1, idx.budgets.obs_max)

    llm = FakeClient([_act("list_regions", page=1), _act("answer", value=[])])
    orch.solve_qa(_task(), tmp_path, idx, llm=llm, run_id="paged", window=10000)
    assert orch.LIST_REGIONS_TOOL in llm.calls[0]["messages"][0]["content"]
    assert summary in llm.calls[0]["messages"][1]["content"]
    assert orch.list_regions(regions, 1, idx.budgets.obs_max) in llm.calls[1]["messages"][1]["content"]


def test_list_regions_can_page_one_very_large_region() -> None:
    region = Region("r0", [f"shop/ext_{i:02d}/billing_module_{i:03d}.py" for i in range(300)], 118_000)
    page = orch.list_regions([region], 1, 1600)
    count = int(page.splitlines()[0].rsplit("/", 1)[-1])
    assert count > 1
    files = []
    for n in range(1, count + 1):
        page = orch.list_regions([region], n, 1600)
        assert tokens.estimate(page) <= 1600
        for line in page.splitlines()[1:]:
            files.extend(line.split(": ", 1)[1].split())
    assert files == region.files


@pytest.mark.parametrize(("count", "multi_agent"), ((12, True), (30, False)))
def test_sweep_unavailable_at_small_scale_or_in_c1(tmp_path: Path, count: int, multi_agent: bool) -> None:
    regions = [Region(f"r{i}", [f"m{i}.py"], 2) for i in range(count)]
    llm = FakeClient([_act("sweep", question="Find candidates"), _act("answer", value=[])])
    orch.solve_qa(_task(), tmp_path, _index(tmp_path, regions), llm=llm,
                  run_id="no-sweep", window=10000, multi_agent=multi_agent)
    assert "sweep" not in llm.calls[0]["messages"][0]["content"]
    assert "Invalid or unknown action 'sweep'" in llm.calls[1]["messages"][1]["content"]


def test_sweep_fanout_multilevel_reduction_and_step_budget(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "2")
    regions = []
    for i in range(30):
        file = f"m{i}.py"
        (tmp_path / file).write_text(f"RATE = {i}\n")
        regions.append(Region(f"r{i}", [file], 4))
    names = ["shop." + "long_extension_component_" * 16 + f".helper_{i}" for i in range(3)]
    question = "Which helpers differ from their siblings?"
    barrier = Barrier(2)
    lock = Lock()
    active = peak = 0
    asked: list[int] = []
    lead_inputs: list[list[dict]] = []

    def respond(messages: list[dict]) -> str:
        nonlocal active, peak
        system, user = [msg["content"] for msg in messages]
        if system == SWEEP_SYSTEM:
            i = int(user.split("### m", 1)[1].split(".py", 1)[0])
            assert user.endswith(question)
            with lock:
                asked.append(i)
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait(timeout=3)
                if i == 29:
                    raise ContextOverflow("fixture overflow")
                if i == 26:
                    return json.dumps({"answer": "No findings", "evidence": ["m26.py:1"]})
                if i > 26:
                    return json.dumps({"answer": "No findings in this region.", "evidence": []})
                return json.dumps({"candidates": [
                    {"candidate": names[i % 3], "evidence": [f"helpers.py:{i % 3 + 1}"]},
                ]})
            finally:
                with lock:
                    active -= 1
        if system == LEAD_SYSTEM:
            batch = json.loads(user)
            lead_inputs.append(batch)
            return json.dumps({"candidates": [
                {"candidate": "made.up.helper", "regions": ["r99"], "evidence": ["invented.py:9"]},
                {"candidate": batch[0]["candidate"], "regions": ["r99"], "evidence": ["invented.py:9"]},
            ]})
        if "this is your last step" in user:
            return _act("answer", value=names)
        if "# Step 1." in user:
            return _act("sweep", question=question)
        return _act("calc", expr="1+1")

    llm = FakeClient(responder=respond)
    window = 3600
    out = orch.solve_qa(_task(), tmp_path, _index(tmp_path, regions, obs_max=740),
                        llm=llm, run_id="audit", window=window)
    assert "error" not in out.meta and out.meta["trace"][0]["action"] == "sweep"
    assert sorted(asked) == list(range(30)) and peak == 2
    assert any(len(row["regions"]) > 1 for batch in lead_inputs for row in batch)
    assert out.meta["sweep_batches"] == len(lead_inputs)
    assert out.meta["steps"] == 20 + 2 * len(lead_inputs)
    ordinary = [c for c in llm.calls if c["run_id"] == "audit"]
    assert orch.SWEEP_AUDIT_GUIDANCE in ordinary[0]["messages"][0]["content"]
    assert orch.AUDIT_GUIDANCE not in ordinary[0]["messages"][0]["content"]
    second_prompt = ordinary[1]["messages"][1]["content"]
    assert "Regions asked (30): " + ", ".join(f"r{i}" for i in range(30)) in second_prompt
    assert "2 regions: no findings" in second_prompt and "r29: region too large" in second_prompt
    assert "No findings (r26) — m26.py:1" in second_prompt
    for i, name in enumerate(names):
        assert second_prompt.count(name) == 1 and f"helpers.py:{i + 1}" in second_prompt
    assert all(s not in second_prompt for s in ("made.up.helper", "invented.py:9", "r99", "truncated"))
    assert all(row["candidate"] in {*names, "No findings"} for batch in lead_inputs for row in batch)
    roles = [c["run_id"] for c in llm.calls]
    assert roles.count("audit.expert") == 30 and roles.count("audit.lead") == len(lead_inputs)
    for call in llm.calls:
        size = sum(tokens.estimate(m["content"]) for m in call["messages"])
        assert size + call["max_tokens"] <= call["window"] == window
        assert call["json_mode"]


def test_sweep_caps_reduction_depth_and_marks_truncation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ASES_SWEEP_CONCURRENCY", raising=False)
    regions = []
    for i in range(13):
        file = f"m{i}.py"
        (tmp_path / file).write_text("RATE = 3\n")
        regions.append(Region(f"r{i}", [file], 4))

    def respond(messages: list[dict]) -> str:
        system, user = [msg["content"] for msg in messages]
        if system == LEAD_SYSTEM:
            return json.dumps({"candidates": json.loads(user)})
        file = user.splitlines()[0].removeprefix("### ")
        return json.dumps({"candidates": [
            {"candidate": f"shop.{Path(file).stem}.misbehaving_candidate", "evidence": [f"{file}:1"]},
        ]})

    llm = FakeClient(responder=respond)
    result = sweep(_index(tmp_path, regions), tmp_path, "List the candidates", llm=llm,
                   run_id="crowded", window=10000, observation_budget=145)
    assert result.batches == MAX_LEAD_DEPTH == 4
    assert "Regions asked (13)" in result.text and "Failures: none" in result.text
    assert "shop.m0.misbehaving_candidate (r0) — m0.py:1" in result.text
    assert "[...truncated:" in result.text and tokens.estimate(result.text) <= 145
