import json
from dataclasses import replace

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import orchestrator, question_split
from ases.core.expert_messages import STRUCTURED_ADDRESSES
from ases.core.messages import Claim, ContextMessage
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index.partition import Region
from ases.knowledge.view import with_regions


def _index_with_scattered_matches(root, profile):
    files = {
        "checkout.py": "import schedule\n\ndef settlement_surcharge():\n    return schedule.fee()\n",
        "sales.py": "def settlement_surcharge_estimate():\n    return 9\n",
        "schedule.py": "def fee():\n    return 3\n",
        "warehouse.py": "def crate():\n    return 'wood'\n",
        "zone.py": "def region():\n    return 'east'\n",
    }
    for name, source in files.items():
        (root / name).write_text(source, encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(root, llm=None, run_id="test", window=10_000, profile=profile)
    cap = 85
    sizes = idx.graph.files
    directory = [Region(f"static{i}", paths, sum(sizes[path] for path in paths)) for i, paths in enumerate([
        ["checkout.py", "warehouse.py"], ["sales.py"], ["schedule.py", "zone.py"],
    ])]
    view = with_regions(replace(idx.knowledge, region_cap=cap), directory) if idx.knowledge else None
    return replace(idx, regions=directory, budgets=replace(idx.budgets, region_cap=cap), knowledge=view)


@pytest.mark.parametrize("profile", ["code", "knowledge"])
def test_question_repacking_uses_lexical_scores_edges_and_a_run_local_cache(tmp_path, monkeypatch, profile):
    idx = _index_with_scattered_matches(tmp_path, profile)
    question = "settlement surcharge"
    split = question_split.split_for_question(idx, question)
    alternate = split.index
    assert set(alternate.regions[0].files) == {"checkout.py", "sales.py", "schedule.py"}
    assert [region.files for region in alternate.regions[1:]] == [["warehouse.py"], ["zone.py"]]
    assert split.moved_files == 3
    assert set(split.top_files) == {"checkout.py", "sales.py", "schedule.py"}
    assert {r.id for r in alternate.regions}.isdisjoint(r.id for r in idx.regions)
    assert all(region.tokens <= idx.budgets.region_cap for region in alternate.regions)
    assert len(idx.regions) == 3 and idx.regions[0].files == ["checkout.py", "warehouse.py"]
    new = question_split.split_for_question(replace(idx), question)
    assert alternate.regions == new.index.regions
    if profile == "knowledge":
        assert alternate.regions[0].id in alternate.repo_map
        assert alternate.repo_map == new.index.repo_map
    different = question_split.split_for_question(idx, "crate")
    assert different.top_files[0] == "warehouse.py"
    assert {r.id for r in different.index.regions}.isdisjoint(r.id for r in alternate.regions)

    def fail(*args):
        raise AssertionError("The question split should be cached")

    monkeypatch.setattr(question_split, "_scores", fail)
    assert question_split.split_for_question(idx, question) is split


def test_cjk_terms_match_inside_longer_words(tmp_path):
    (tmp_path / "policy.md").write_text("# 跨境退款规则\n订单可退还。\n", encoding="utf-8", newline="\n")
    (tmp_path / "other.md").write_text("# 企业充值规则\n余额可增加。\n", encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="test", window=10_000, profile="knowledge")
    result = question_split.split_for_question(idx, "如何退款")
    assert result.top_files == ("policy.md",)


def test_packing_checks_tighter_arrangement_for_small_candidate_sets():
    sizes = dict(zip("abcdef", [6, 5, 3, 2, 2, 2], strict=True))
    regions = question_split._pack_relevant(sizes, 10)
    assert len(regions) == 2
    assert all(region.tokens == 10 for region in regions)
    assert sorted(path for region in regions for path in region.files) == sorted(sizes)


@pytest.mark.parametrize("tool", ["ask_region", "sweep"])
def test_qa_uses_question_regions_for_expert_calls_and_reports_metadata(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "1")
    idx = _index_with_scattered_matches(tmp_path, "code")
    task = Task("sample", "T2", 0, 0, "settlement surcharge")
    split = question_split.split_for_question(idx, task.prompt)
    region_id = split.index.regions[0].id
    requests = 0

    def reply(messages):
        nonlocal requests
        system, user = [message["content"] for message in messages]
        if "You are the orchestrator" not in system:
            return '{"answer":"no findings","evidence":[]}'
        requests += 1
        assert region_id in user and "static0:" not in user
        if requests == 1:
            return json.dumps({"action": tool, "args": {"region": region_id, "question": task.prompt}})
        return '{"action":"answer","args":{"value":3}}'

    client = FakeClient(responder=reply)
    counted = []
    result = orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="qa", window=10_000, index=idx,
                                on_region_count=counted.append, techniques=Techniques(split="question", sweep="on"))
    assert counted == [len(split.index.regions)]
    assert result.meta["split"] == {"mode": "question", "moved_files": 3, "top_files": list(split.top_files)}
    assert result.meta["regions"] == len(split.index.regions)
    experts = [call["messages"][1]["content"] for call in client.calls if call["run_id"] == "qa.expert"]
    assert len(experts) == (1 if tool == "ask_region" else len(split.index.regions))
    assert all(file in experts[0] for file in ("checkout.py", "sales.py", "schedule.py"))
    assert "warehouse.py" not in experts[0]


def test_auto_and_static_send_identical_prompts(tmp_path):
    idx = _index_with_scattered_matches(tmp_path, "code")
    task = Task("sample", "T2", 0, 0, "settlement surcharge")
    calls = []
    for mode in ("auto", "static"):
        client = FakeClient(replies=['{"action":"answer","args":{"value":3}}'])
        result = orchestrator.solve_qa(task, tmp_path, idx, llm=client, run_id="qa", window=10_000,
                                       techniques=Techniques(split=mode))
        assert "split" not in result.meta
        calls.extend(client.calls)
    assert calls[0] == calls[1]
    assert not idx.question_splits


@pytest.mark.parametrize("tool", ["ask_region", "sweep"])
def test_question_region_ids_resolve_for_recursive_experts(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "1")
    (tmp_path / "policy.md").write_text("# Old policy\n" + "Archived settlement details.\n" * 700 +
                                        "# Current surcharge\nThe current surcharge is 7913.\n", encoding="utf-8", newline="\n")
    (tmp_path / "dispatch.log").write_text("INFO dispatch completed\n" * 100, encoding="utf-8", newline="\n")
    window = 5400
    task = Task("qa", "T2", 0, 0, "What is the current settlement surcharge?")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="qa", window=window, profile="knowledge")
    split = question_split.split_for_question(idx, task.prompt)
    region = next(region for region in split.index.regions if "policy.md" in region.files)
    assert region.id not in {original.id for original in idx.regions}
    parents, leaves = 0, 0

    def respond(messages):
        nonlocal parents, leaves
        system, user = [message["content"] for message in messages]
        claims = []
        if system.startswith("You are the orchestrator"):
            parents += 1
            if parents == 1:
                assert region.id in user
                return json.dumps({"action": tool, "args": {"region": region.id, "question": task.prompt}})
            assert "Unknown region" not in user
            assert "The confirmed surcharge is 7913" in user
            return '{"action":"answer","args":{"value":7913}}'
        if "one sub-block" in system:
            leaves += 1
            assert STRUCTURED_ADDRESSES in system
            if "The current surcharge is 7913." in user:
                claims.append(Claim("c", "The confirmed surcharge is 7913", ["policy.md#current-surcharge"],
                                    "high", "read"))
        return ContextMessage("expert", "board", "finding", claims).to_json()

    client = FakeClient(responder=respond)
    result = orchestrator.solve(task, tmp_path, llm=client, pi=None, run_id="qa", window=window, index=idx,
                                techniques=Techniques(protocol="v2", split="question", recursive="on", sweep="on"))
    assert result.answer == 7913 and leaves > 1
    assert result.meta["split"]["mode"] == "question"
    board = json.loads((tmp_path / ".ases/board/qa.json").read_text(encoding="utf-8"))
    assert any(entry["author"] == f"expert:{region.id}" and entry["basis"] == "read" for entry in board["entries"])
    for call in client.calls:
        assert sum(tokens.estimate(message["content"]) for message in call["messages"]) + call["max_tokens"] <= window
