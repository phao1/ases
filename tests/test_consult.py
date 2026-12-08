import json

from ases import tokens
from ases.bench.schema import Task
from ases.core.blackboard import Blackboard
from ases.core.consult import consult
from ases.core.handoff import HandoffRecorder, read_events
from ases.core.messages import Claim, ContextMessage
from ases.core.orchestrator import build_index, solve_qa
from ases.gateway.client import BudgetExhausted, FakeClient
from ases.index.partition import Region


def _write(root, name, source):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8", newline="\n")


def _reply(*claims, kind="finding"):
    return ContextMessage("fixture", "fixture", kind, list(claims)).to_json()


def _index(root, window):
    return build_index(root, llm=None, run_id="fixture", window=window, profile="knowledge")


def _under_window(llm):
    for call in llm.calls:
        assert sum(tokens.estimate(message["content"]) for message in call["messages"]) + call["max_tokens"] <= call["window"]


def test_addressed_rounds_and_refutation_across_distinct_source(tmp_path):
    _write(tmp_path, "docs/spec.md", "# Policy\n\nThe invoice limit applies to all regions.\n")
    _write(tmp_path, "config/settings.toml", "[limits]\nlimit = 8\n")
    _write(tmp_path, "shop.py", "def invoice():\n    return 8\n")
    idx = _index(tmp_path, 6_000)
    doc_node = next(node.id for node in idx.knowledge.tree.nodes.values() if node.address == "docs/spec.md#policy")
    recorder = HandoffRecorder(tmp_path / "handoffs" / "run.jsonl", "C-consult-r0")
    board = Blackboard(recorder)

    def respond(messages):
        prompt = messages[-1]["content"]
        if "# Round 1 ask" in prompt:
            assert "### docs/spec.md#policy" in prompt and "settings.toml" not in prompt
            return _reply(Claim("rule", "All regions use the invoice limit", ["docs/spec.md#policy"],
                                "high", "read", rule_ids=("INV-1",)))
        if "# Round 2 ask" in prompt:
            assert "# Premises from round 1" in prompt and "c000001" in prompt
            assert "INV-1" in prompt and "docs/spec.md#policy" in prompt
            assert "### config/settings.toml" in prompt and "### shop.py" not in prompt
            return _reply(Claim("limit", "The configured limit is 8", ["key:config/settings.toml#limits.limit"],
                                "high", "read", rule_ids=("INV-1",)))
        assert "# Premises from round 2" in prompt and "c000002" in prompt
        assert "key:config/settings.toml#limits.limit" in prompt and "docs/spec.md#policy" in prompt
        return _reply(Claim("dispute", "The invoice code is unconditional", ["sym:shop.invoice"],
                            "high", "read", refutes="c000002"), kind="refute")

    llm = FakeClient(responder=respond)
    result = consult(idx, tmp_path, "Do invoices use the setting?", [
        {"scope": doc_node, "ask": "Find the rule"},
        {"scope": "config", "ask": "Read the parameter"},
        {"scope": "code", "ask": "Check the implementation"},
    ], llm=llm, run_id="C-consult-r0", window=6_000, observation_budget=1_000,
        board=board, max_calls=8, recorder=recorder)

    assert result.calls == 3
    assert [call["run_id"] for call in llm.calls] == ["C-consult-r0.consult"] * 3
    assert [entry.status for entry in board.entries.values()] == ["proposed", "conflict", "conflict"]
    assert board.entries["c000003"].refutes == "c000002"
    assert "refutes=c000002" in board.query("conflict", 1, 1_000).text
    assert all(event.call_run_id.endswith(".consult") for event in read_events(recorder.path) if event.kind == "load")
    _under_window(llm)


def test_regions_split_to_fit_with_compressed_addressed_premises(tmp_path):
    monkey_window = 2_900
    _write(tmp_path, "docs/spec.md", "# Limits\n\nThe ceiling is ten units.\n")
    source = "".join(f"# line-{i:03} " + "word " * 24 + "\n" for i in range(46))
    source += "# long line " + "detail " * 130 + "\n"
    _write(tmp_path, "service.py", source)
    idx = _index(tmp_path, monkey_window)
    idx.regions = [Region("docs-region", ["docs/spec.md"], 20), Region("code-region", ["service.py"], 2_000)]
    local_round = {"scope": "code-region", "ask": "Inspect every source line."}

    def run(with_premises):
        def reply(messages):
            user = messages[-1]["content"]
            if "# Round 1 ask\nExtract the limit" in user:
                return _reply(*(Claim(f"cap-{i}", "The ceiling is ten units. " + "explanation " * 32,
                                     ["docs/spec.md#limits"], "high", "read", rule_ids=("CAP-10",))
                                for i in range(48)))
            if with_premises:
                before, _, after = user.partition("# Source\n")
                assert "docs/spec.md#limits" in before and "CAP-10" in before
                assert "Claims cut:" in before
                assert "docs/spec.md#limits" not in after
            return _reply()

        plan = [{"scope": "docs", "ask": "Extract the limit"}, local_round] if with_premises else [local_round]
        llm = FakeClient(responder=reply)
        result = consult(idx, tmp_path, "Check the quota.", plan, llm=llm, run_id="split", window=monkey_window,
                         observation_budget=650, board=Blackboard(), max_calls=20)
        assert "Incomplete" not in result.text
        _under_window(llm)
        return [call["messages"][-1]["content"].partition("# Source\n")[2] for call in llm.calls if
                "### service.py" in call["messages"][-1]["content"]]

    baseline = run(False)
    split = run(True)
    assert len(baseline) == 2 and len(split) > len(baseline)
    for i in range(46):
        assert sum(chunk.count(f"# line-{i:03} ") for chunk in split) == 1
    assert "".join(split).count("detail ") == 130
    assert sorted(split) == sorted(run(True))


def test_consult_respects_shared_task_cap_and_stops_when_gateway_denies(tmp_path, monkeypatch):
    _write(tmp_path, "examples.py", "def one():\n    return 1\n")
    idx = _index(tmp_path, 6_000)
    plan = [{"scope": "code", "ask": "Count functions"}]
    monkeypatch.setenv("ASES_C_RUN_CALLS", "1")
    called = 0

    def respond(messages):
        nonlocal called
        prompt = messages[-1]["content"]
        if "# Round 1 ask" in prompt:
            return _reply()
        called += 1
        if called <= 2:
            assert "- consult {" in messages[0]["content"]
            return json.dumps({"action": "consult", "question": "How many?", "rounds": plan})
        assert "Consult call limit reached" in prompt
        return '{"action":"answer","value":1}'

    llm = FakeClient(responder=respond)
    outcome = solve_qa(Task("cap", "T2", 1, 200, "How many?"), tmp_path, idx, llm=llm,
                       run_id="C-cap-r0", window=6_000, protocol="v2", max_steps=3)
    assert outcome.answer == 1
    assert sum(call["run_id"] == "C-cap-r0.consult" for call in llm.calls) == 1

    def deny(_):
        raise BudgetExhausted("fixture fuse")

    llm = FakeClient(responder=deny)
    result = consult(idx, tmp_path, "Check again", plan * 3, llm=llm, run_id="deny", window=6_000,
                     observation_budget=600, board=Blackboard(), max_calls=20)
    assert result.calls == 1 and "BudgetExhausted" in result.text
    assert len(llm.calls) == 1
