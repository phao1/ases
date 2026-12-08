import json
from collections import Counter
from pathlib import Path
from threading import Barrier, Lock

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator as orch
from ases.core.experts import EXPERT_OUTPUT, SWEEP_SYSTEM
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


def _regions(root: Path, count: int = 13) -> list[Region]:
    regions = []
    for i in range(count):
        file = f"m{i}.py"
        (root / file).write_text(f"RATE = {i}\n", encoding="utf-8", newline="\n")
        regions.append(Region(f"r{i}", [file], 4))
    return regions


def _assert_window(llm: FakeClient, window: int) -> None:
    for call in llm.calls:
        prompt = sum(tokens.estimate(m["content"]) for m in call["messages"])
        assert prompt + call["max_tokens"] <= call["window"] == window
        assert call["json_mode"]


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


@pytest.mark.parametrize("compact", (False, True), ids=("union-fits", "compact-fits"))
def test_sweep_fits_without_lead(tmp_path: Path, compact: bool) -> None:
    regions = _regions(tmp_path)
    name = "shop.helpers.apply_rule"
    evidence = [f"helpers.py:{n}" for n in range(1, 21 if compact else 4)]
    shown = evidence[:2] if compact else evidence
    reply = json.dumps({"candidates": [{"candidate": name, "evidence": [evidence[0], *evidence]}]})
    llm = FakeClient(responder=lambda _: reply)
    ids = ", ".join(r.id for r in regions)
    expected = (f"Regions asked (13): {ids}\n0 regions: no findings\nFailures: none\nCandidates:"
                f"\n- {name} ({ids}) — {', '.join(shown)}")
    result = sweep(_index(tmp_path, regions), tmp_path, "Find candidates", llm=llm,
                   run_id="fits", window=3600, observation_budget=tokens.estimate(expected))
    assert result.text == expected and result.batches == 0
    assert [call["run_id"] for call in llm.calls] == ["fits.expert"] * len(regions)
    _assert_window(llm, 3600)


def test_sweep_expert_budgets_separators_between_files(tmp_path: Path) -> None:
    files = [f"m{i:03}.py" for i in range(500)]
    source = "VALUE = 123456"
    for file in files:
        (tmp_path / file).write_text(f"{source}\n", encoding="utf-8", newline="\n")
    question = "Find candidates"
    file_cost = tokens.estimate(f"### {files[0]}\n   1| {source}")
    window = EXPERT_OUTPUT + tokens.estimate(SWEEP_SYSTEM) + tokens.estimate(question) + 300 + len(files) * file_cost
    index = _index(tmp_path, [Region("r0", files, len(files) * tokens.estimate(source))])
    llm = FakeClient([json.dumps({"answer": "no findings"})])
    result = sweep(index, tmp_path, question, llm=llm, run_id="packed", window=window, observation_budget=220)
    assert [call["run_id"] for call in llm.calls] == ["packed.expert"]
    assert "files omitted for context" in result.text
    _assert_window(llm, window)


def test_sweep_fanout_triage_and_step_budget(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "2")
    regions = _regions(tmp_path, 30)
    names = [f"shop.extension_{i}.helper" for i in range(3)]
    vague_evidence = [("helpers.py:3 " + "Ambiguous behavior. " * 14).rstrip(), "helpers.py:4", "helpers.py:5"]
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
                    {"candidate": names[i % 3],
                     "evidence": vague_evidence if i % 3 == 2 else [f"helpers.py:{i % 3 + 1}"]},
                ]})
            finally:
                with lock:
                    active -= 1
        if system == LEAD_SYSTEM:
            batch = json.loads(user)
            lead_inputs.append(batch)
            return json.dumps({
                "keep": [names[0], "made.up.helper"],
                "drop": [{"candidate": names[2], "reason": "No concrete deviation cited"},
                         {"candidate": "made.up.drop", "reason": "An invented name"},
                         {"candidate": names[0], "reason": "Conflicting decision"}],
            })
        if "this is your last step" in user:
            return _act("answer", value=names[:2])
        if "# Step 1." in user:
            return _act("sweep", question=question)
        return _act("calc", expr="1+1")

    llm = FakeClient(responder=respond)
    window = 3600
    out = orch.solve_qa(_task(), tmp_path, _index(tmp_path, regions, obs_max=205),
                        llm=llm, run_id="audit", window=window)
    assert "error" not in out.meta and out.meta["trace"][0]["action"] == "sweep"
    assert sorted(asked) == list(range(30)) and peak == 2
    assert out.meta["sweep_batches"] == len(lead_inputs) == 1
    assert [row["candidate"] for row in lead_inputs[0]] == [*names, "No findings"]
    assert all(len(row["regions"]) > 1 for row in lead_inputs[0][:3])
    assert lead_inputs[0][2]["evidence"] == vague_evidence
    assert out.meta["steps"] == 20 + 2 * len(lead_inputs)
    ordinary = [c for c in llm.calls if c["run_id"] == "audit"]
    assert orch.SWEEP_AUDIT_GUIDANCE in ordinary[0]["messages"][0]["content"]
    assert orch.AUDIT_GUIDANCE not in ordinary[0]["messages"][0]["content"]
    second_prompt = ordinary[1]["messages"][1]["content"]
    assert "Regions asked (30): " + ", ".join(f"r{i}" for i in range(30)) in second_prompt
    assert "2 regions: no findings" in second_prompt
    assert "Failures: invented: 2, r29: region too large" in second_prompt
    assert "No findings (r26) — m26.py:1" in second_prompt
    for i, name in enumerate(names[:2]):
        assert second_prompt.count(name) == 1 and f"helpers.py:{i + 1}" in second_prompt
    assert second_prompt.count(names[2]) == 1
    assert f"\nDropped by lead (1): {names[2]}\n\n" in second_prompt
    assert all(s not in second_prompt for s in ("made.up.", "helpers.py:3", "No concrete deviation", "truncated"))
    roles = [c["run_id"] for c in llm.calls]
    assert roles.count("audit.expert") == 30 and roles.count("audit.lead") == 1
    _assert_window(llm, window)


def test_sweep_triages_multiple_levels_in_a_tiny_window(tmp_path: Path) -> None:
    regions = _regions(tmp_path)
    names = [f"shop.m{i}.audit_helper" for i in range(len(regions))]
    seen: Counter[str] = Counter()

    def respond(messages: list[dict]) -> str:
        system, user = [msg["content"] for msg in messages]
        if system == LEAD_SYSTEM:
            keep, drop = [], []
            for row in json.loads(user):
                name = row["candidate"]
                i = names.index(name)
                seen[name] += 1
                if i % 2 or (seen[name] == 2 and i > 2):
                    drop.append({"candidate": name, "reason": "Same behavior as siblings"})
                else:
                    keep.append(name)
            return json.dumps({"keep": keep, "drop": drop})
        file = user.splitlines()[0].removeprefix("### ")
        i = int(Path(file).stem[1:])
        return json.dumps({"candidates": [{
            "candidate": names[i],
            "evidence": [f"{file}:1 RATE = {i} for the shipping total calculation",
                         f"{file}:2 The standard rule multiplies the subtotal by RATE"],
        }]})

    llm = FakeClient(responder=respond)
    window, budget = 1860, 220
    result = sweep(_index(tmp_path, regions), tmp_path, "Find candidates", llm=llm,
                   run_id="tiny", window=window, observation_budget=budget)
    assert seen == {name: 1 if i % 2 else 2 for i, name in enumerate(names)}
    assert result.batches > 2
    body, footer = result.text.rsplit("\n", 1)
    assert all(f"\n- {names[i]} " in body for i in (0, 2))
    dropped = names[1::2] + names[4::2]
    assert footer == f"Dropped by lead (11): {', '.join(dropped)}"
    assert all(name not in body for name in dropped)
    assert tokens.estimate(result.text) <= budget
    assert Counter(call["run_id"] for call in llm.calls) == {
        "tiny.expert": len(regions), "tiny.lead": result.batches,
    }
    _assert_window(llm, window)


def test_sweep_abbreviates_dropped_names_to_fit(tmp_path: Path) -> None:
    regions = _regions(tmp_path)
    names = [f"shop.m{i}.vague_candidate" for i in range(len(regions))]

    def respond(messages: list[dict]) -> str:
        system, user = [msg["content"] for msg in messages]
        if system == LEAD_SYSTEM:
            return json.dumps({"keep": [], "drop": [
                {"candidate": row["candidate"], "reason": "No evidence"} for row in json.loads(user)
            ]})
        file = user.splitlines()[0].removeprefix("### ")
        return json.dumps({"candidates": [{"candidate": names[int(Path(file).stem[1:])]}]})

    llm = FakeClient(responder=respond)
    result = sweep(_index(tmp_path, regions), tmp_path, "Find candidates", llm=llm,
                   run_id="drops", window=3600, observation_budget=95)
    assert result.batches == 1
    body, footer = result.text.rsplit("\n", 1)
    assert body.endswith("Failures: none\nCandidates:")
    assert footer.startswith("Dropped by lead (13): ")
    *shown, omitted = footer.removeprefix("Dropped by lead (13): ").split(", ")
    assert 0 < len(shown) < len(names) and shown == names[:len(shown)]
    assert omitted == f"… and {len(names) - len(shown)} more"
    assert tokens.estimate(result.text) <= 95
    _assert_window(llm, 3600)


@pytest.mark.parametrize("budget", (145, 45))
def test_sweep_caps_reduction_depth_and_marks_truncation(tmp_path: Path, monkeypatch, budget: int) -> None:
    monkeypatch.delenv("ASES_SWEEP_CONCURRENCY", raising=False)
    regions = _regions(tmp_path)
    dropped = "shop.m12.end"

    def respond(messages: list[dict]) -> str:
        system, user = [msg["content"] for msg in messages]
        if system == LEAD_SYSTEM:
            names = [row["candidate"] for row in json.loads(user)]
            if dropped in names:
                return json.dumps({"keep": [name for name in names if name != dropped] + ["invented.name"],
                                   "drop": [{"candidate": dropped, "reason": "Same behavior as siblings"}]})
            return json.dumps({"keep": names, "drop": []})
        file = user.splitlines()[0].removeprefix("### ")
        name = dropped if file == "m12.py" else f"shop.{Path(file).stem}.misbehaving_candidate"
        return json.dumps({"candidates": [{"candidate": name, "evidence": [f"{file}:1"]}]})

    llm = FakeClient(responder=respond)
    result = sweep(_index(tmp_path, regions), tmp_path, "List the candidates", llm=llm,
                   run_id="crowded", window=10000, observation_budget=budget)
    assert result.batches == MAX_LEAD_DEPTH == 4
    assert "Regions asked (13)" in result.text and "Failures: invented: 1" in result.text
    if budget == 145:
        assert "shop.m0.misbehaving_candidate (r0) — m0.py:1" in result.text
    assert result.text.endswith(f"[...truncated: additional sweep results omitted]\nDropped by lead (1): {dropped}")
    assert tokens.estimate(result.text) <= budget
    _assert_window(llm, 10000)
