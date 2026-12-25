"""Paired E7 checks with the same source tree and a scripted expert, no provider."""

import json

import pytest

from ases import tokens
from ases.bench import formal_v2
from ases.bench.runners import RunContext, run_one
from ases.bench.schema import Task
from ases.bench.synthdocs import make_tasks
from ases.core.blackboard import Blackboard
from ases.core.consult import consult
from ases.core.messages import Claim, ContextMessage
from ases.core.orchestrator import build_index, solve_qa
from ases.core.techniques import Techniques
from ases.core.trace import TraceRecorder
from ases.gateway.client import BudgetExhausted, FakeClient
from ases.index.partition import Region
from ases.ledger import Ledger

_ROUNDS = [{"scope": "docs", "ask": "Find the active rule"},
           {"scope": "config", "ask": "Find the rate"},
           {"scope": "code", "ask": "Check the function"}]
_FILES = {"spec.md": "# Policy\n\nUse the customer rate.\n",
          "settings.toml": "[rates]\nrate = 21\n",
          "shop.py": "def invoice(rate):\n    return rate + 7\n"}
_WIN = 10_000


def _options(cap):
    return Techniques.from_flags([f"index=knowledge,protocol=v2,consult=on,consult_rounds={cap}"])


@pytest.fixture
def index(tmp_path):
    for path, text in _FILES.items():
        (tmp_path / path).write_text(text, encoding="utf-8", newline="\n")
    idx = build_index(tmp_path, llm=None, run_id="probe", window=_WIN, profile="knowledge")
    assert len(idx.regions) == 1
    return idx


def _reply(messages):
    body = messages[-1]["content"]
    if "# Source\n" not in body:
        if "# Step 1." in body:
            return json.dumps({"action": "consult", "question": "Find the rate.", "rounds": _ROUNDS})
        return '{"action":"answer","value":21}'
    claims = []
    source = body.partition("# Source\n")[2]
    for name, address in (("spec.md", "spec.md#policy"), ("settings.toml", "key:settings.toml#rates.rate"),
                          ("shop.py", "sym:shop.invoice")):
        if f"### {name}" in source:
            claims.append(Claim(name, f"Reviewed {name}", [address], "high", "read", rule_ids=("R1",)))
    return ContextMessage("expert", "board", "finding", claims).to_json()


@pytest.mark.parametrize("separate", [False, True])
def test_end_to_end_three_rounds_and_merged_sources(tmp_path, index, separate, monkeypatch):
    # Two different source placements. Separate regions cannot benefit from local co-reading.
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "1")
    if separate:
        index.regions = [Region(f"r{i}", [path], 100) for i, path in enumerate(_FILES)]
    task = Task("probe", "T8", 0, 0, "Count.", "readonly")
    baseline = []
    for cap in ("auto", "3", "2", "1"):
        fake = FakeClient(responder=_reply)
        trace = TraceRecorder(tmp_path / f"{cap}.json", cap)
        outcome = solve_qa(task, tmp_path, index, llm=fake, run_id=cap, window=_WIN,
                           techniques=_options(cap), state_dir=tmp_path, trace=trace)
        assert outcome.answer == 21
        experts = [call for call in fake.calls if call["run_id"] == cap + ".consult"]
        contents = [c["messages"][-1]["content"] for c in experts]
        sources = "".join(text.partition("# Source\n")[2] for text in contents)
        assert all(sources.count(f"### {name}") == 1 for name in _FILES)
        assert all(any(step["ask"] in text for text in contents) for step in _ROUNDS)
        sizes = [sum(tokens.estimate(m["content"]) for m in c["messages"]) for c in experts]
        assert all(size + c["max_tokens"] <= c["window"] for size, c in zip(sizes, experts))
        if cap == "auto":
            assert "consult_plans" not in outcome.meta
            baseline = contents
            continue
        [stats] = outcome.meta["consult_plans"]
        assert stats["requested"] == 3 and stats["completed"] == stats["planned"] == int(cap)
        assert stats["expert_calls"] == stats["expert_replies"] == len(experts) == (3 if separate else int(cap))
        assert stats["lead_calls"] == stats["failures"] == 0
        assert stats["premises_sent"] == stats["premises_available"] == (2 if separate and cap == "2" else int(cap) - 1)
        assert outcome.meta["techniques"]["consult_rounds"] == cap
        recorded = [json.loads(line) for line in trace.jsonl_path.read_text(encoding="utf-8").splitlines()]
        [event] = [event for event in recorded if event["name"] == "consult_plan"]
        assert event["args"]["expert_calls"] == len(experts)
        if cap == "3":
            assert contents == baseline
            assert "key:settings.toml#rates.rate" in contents[-1].partition("# Source\n")[0]
        if cap == "2":
            assert "spec.md#policy" in contents[-1].partition("# Source\n")[0]
            assert "key:settings.toml#rates.rate" not in contents[-1].partition("# Source\n")[0]
        if cap == "1":
            assert all("# Premises\n(none)" in text for text in contents)
        print(f"regions={len(index.regions)} cap={cap} calls={len(experts)} prompt={sum(sizes)} "
              f"premises={stats['premises_sent']}")


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_default_audit_keeps_lead_and_does_not_fabricate_extra_rounds(tmp_path, index, cap):
    def respond(messages):
        system, body = [message["content"] for message in messages]
        if system.startswith("Reduce audit candidates"):
            assert [item["candidate"] for item in json.loads(body)] == ["shop.invoice"]
            return '{"keep":["shop.invoice"],"drop":[]}'
        if "### shop.py" not in body:
            return _reply(messages)
        item = Claim("review", "Check invoice", ["sym:shop.invoice"], "high", "read", "shop.invoice", "positive")
        return ContextMessage("expert", "board", "finding", [item]).to_json()

    fake = FakeClient(responder=respond)
    result = consult(index, tmp_path, "Audit pricing", llm=fake, run_id="audit", window=_WIN,
                     observation_budget=1000, board=Blackboard(), max_calls=3, round_cap=cap)
    assert result.stats["requested"] == 2 and result.stats["completed"] == min(2, cap)
    assert result.stats["lead_calls"] == 1 and result.calls == len(fake.calls) == min(2, cap) + 1
    assert "shop.invoice" in result.text


def test_merge_does_not_hide_empty_original_scope_or_invalid_limit(tmp_path, index):
    index.regions = [Region("only", ["spec.md", "shop.py"], 50)]
    options = dict(llm=FakeClient(), run_id="empty", window=_WIN, observation_budget=1000, board=Blackboard(), max_calls=8)
    with pytest.raises(ValueError, match="No indexed source.*config"):
        consult(index, tmp_path, "Count", _ROUNDS, **options, round_cap=1)
    for value in (True, 0, 4, 2.0):
        with pytest.raises(ValueError, match="cap"):
            consult(index, tmp_path, "Count", _ROUNDS, **options, round_cap=value)
    assert not options["llm"].calls


def test_merge_respects_call_cap_and_only_counts_delivered_premises(tmp_path, index, monkeypatch):
    monkeypatch.setenv("ASES_SWEEP_CONCURRENCY", "1")
    index.regions = [Region(f"r{i}", [path], 10) for i, path in enumerate(_FILES)]
    options = dict(run_id="short", window=_WIN, observation_budget=1000, board=Blackboard(), round_cap=2)
    result = consult(index, tmp_path, "Count", _ROUNDS, llm=FakeClient(responder=_reply), max_calls=2, **options)
    assert "limit reached" in result.text and result.calls == 2 and result.stats["completed"] == 1
    assert result.stats["failures"] == 1

    def deny_second(messages):
        if "# Round 2 ask" in messages[-1]["content"]:
            raise BudgetExhausted("No more.")
        return _reply(messages)

    result = consult(index, tmp_path, "Count", _ROUNDS, llm=FakeClient(responder=deny_second), max_calls=3, **options)
    assert result.stats["expert_calls"] == 2
    assert result.stats["expert_replies"] == 1 and result.stats["premises_sent"] == 0
    assert result.stats["failures"] == 1 and "BudgetExhausted" in result.text


def test_cli_resolution_resume_and_formal_schema():
    assert "consult_rounds" not in Techniques.options()
    assert "consult_rounds" not in _options("auto").to_dict()
    assert _options(1).for_resume() != _options(2).for_resume()
    assert Techniques.parse(_options(3).to_dict()) == _options(3)
    with pytest.raises(ValueError, match="exploratory"):
        formal_v2._selected_techniques(_options(1))
    with pytest.raises(ValueError, match="helper agents"):
        _options(1).for_run(multi_agent=False, qa=True)
    for bad in ("protocol=v1,consult_rounds=1", "consult=off,consult_rounds=1", "consult_rounds=4"):
        with pytest.raises(ValueError, match="consult_rounds"):
            Techniques.from_flags([bad])


def test_real_synthdocs_run_reports_zero_use_separately_from_merged_plan(tmp_path):
    task = next(t for t in make_tasks(41, 7000) if t.type == "T8")
    for used in (False, True):
        llm = FakeClient(responder=_reply) if used else FakeClient(['{"action":"answer","value":21}'])
        exp = tmp_path / str(used)
        ctx = RunContext(exp, Ledger(exp / "ledger.jsonl"), llm, None, techniques=_options(1),
                         small_window=12_000, record_handoffs=True)
        row = run_one("C", task, ctx)
        assert not row.error and row.meta["techniques"]["consult_rounds"] == "1"
        assert len(row.meta["consult_plans"]) == int(used)
        if used:
            [stats] = row.meta["consult_plans"]
            assert stats["requested"] == 3 and stats["planned"] == 1
            assert stats["expert_calls"] == sum(call["run_id"].endswith(".consult") for call in llm.calls)


def test_invalid_scope_is_logged_without_publishing_the_selector(tmp_path, index):
    fake = FakeClient([json.dumps({"action": "consult", "question": "x",
                                  "rounds": [{"scope": "missing", "ask": "y"}]}),
                       '{"action":"answer","value":7}'])
    outcome = solve_qa(Task("q", "T8", 1, 0, "x"), tmp_path, index, llm=fake, run_id="invalid",
                       window=_WIN, techniques=_options(1), state_dir=tmp_path)
    assert outcome.meta["consult_plans"] == [{"invalid": 1}]
    assert len(fake.calls) == 2


def test_joint_round_preserves_pages_and_deduplicates_repeated_scope(tmp_path, index):
    # Force splitting by reducing the actual request size while keeping the placement unchanged.
    source = "".join(f"# unit{i} " + "word " * 40 + "\n" for i in range(100))
    (tmp_path / "shop.py").write_text(source, encoding="utf-8")
    fake = FakeClient(responder=_reply)
    plan = [*_ROUNDS, {"scope": "code", "ask": "Check a second property"}]
    result = consult(index, tmp_path, "Count", plan, llm=fake, run_id="split",
                     window=2500, observation_budget=600, board=Blackboard(), max_calls=20, round_cap=1)
    assert result.stats["requested"] == 4 and result.stats["planned"] == 1
    assert result.stats["failures"] == 0 and result.calls > 1
    sources = []
    for call in fake.calls:
        assert sum(tokens.estimate(m["content"]) for m in call["messages"]) + call["max_tokens"] <= call["window"]
        ask, _, source = call["messages"][-1]["content"].partition("# Source\n")
        assert plan[-1]["ask"] in ask
        sources.append(source)
    full = "".join(sources)
    assert all(full.count(f"# unit{i} ") == 1 for i in range(100))
