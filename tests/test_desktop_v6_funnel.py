"""Attribution must join primary source reads with one visible, correct item."""
from dataclasses import replace
import json

import pytest

from ases import tokens
from ases.bench.schema import RunResult, Task
from ases.core.handoff import Address, Claim, HandoffEvent, HandoffRecorder, read_events
from ases.core.messages import Claim as Statement, ContextMessage
from ases.core.orchestrator import build_index, solve_qa
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from scripts.desktop_v6_delivery import capture
from scripts.desktop_v6_funnel import funnel


@pytest.fixture
def audit(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "rates.py").write_text("def bad():\n    return 17\n", encoding="utf-8")
    task = Task("audit", "T6", 1, 0, "Find policy violations.", "readonly", k=1,
                meta={"violations": ["rates.bad"],
                      "patch": [dict(file="rates.py", old="return 7", new="return 17")]})
    idx = build_index(root, llm=None, run_id="pre", window=200000, profile="knowledge")
    return task, root, idx


def test_real_qa_receipts_and_linked_gain(audit, tmp_path):
    task, root, idx = audit
    modes = Techniques.from_flags(["index=knowledge,protocol=v2,global_view=on,split=static,"
                                    "consult=off,sweep=off,recursive=off,verify=on,resolve=auto"])
    finding = Statement("a", "candidate", ["rates.py:L2-2"], "high", "read", "rates.bad", "positive")
    llm = FakeClient([
        json.dumps(dict(action="ask_region", args=dict(region=idx.regions[0].id, question="Check numbers"))),
        ContextMessage("fixture", "board", "finding", [finding]).to_json(),
        '{"action":"read","args":{"address":"rates.py:L2-2"}}',
        '{"action":"answer","args":{"value":["rates.bad"]}}',
    ])
    log = tmp_path / "handoff"
    with capture() as receipts:
        result = solve_qa(task, root, idx, llm=llm, run_id="c", window=200000, multi_agent=True, techniques=modes,
                          recorder=HandoffRecorder(log, "c"), state_dir=tmp_path / "state")
    assert "rates.py:L2-2" in llm.calls[2]["messages"][1]["content"]
    row = RunResult(task.id, "C", "c", True, answer_text=result.answer_text, meta=result.meta)
    solo = RunResult(task.id, "C1", "solo", False, answer_text="ANSWER=none")
    events = read_events(log)
    counts = funnel(task, root, events, row, receipts, solo=solo)
    full = tokens.estimate((root / "rates.py").read_text(encoding="utf-8"))
    assert counts == dict(truth_items=1, expert_calls=1, expert_regions=1, main_visible=1, expert_visible=1,
                          visible=1, proposed=1, grounded=1, novel=1, delivered=1, rechecked=1, adopted=1,
                          adopted_regions=1, linked=1, final_hits=1, false_positives=0, unique_source_estimate=full,
                          main_source_estimate=tokens.estimate("    return 17\n"), expert_source_estimate=full)
    assert funnel(task, root, events, row, receipts, solo=replace(solo, answer_text="ANSWER=bad"))["linked"] == 0
    assert funnel(task, root, events, row, [])["adopted"] == 0


@pytest.fixture
def record(audit):
    task, root, idx = audit
    who = "expert:" + idx.regions[0].id
    source = Address("rates.py", 1, 2)
    claim = Claim("rates.bad", (Address.symbol("rates.bad"),), "proposed", "positive")
    events = [
        HandoffEvent(0., "c", "c.expert", 0, "repository", who, "load", addresses=(source,)),
        HandoffEvent(1., "c", "c.expert", 0, who, "board", "claim", claims=(claim,)),
        HandoffEvent(2., "c", "c", 2, "tool:read", "orchestrator", "load", addresses=(source,)),
        HandoffEvent(3., "c", "c", 3, "orchestrator", "user", "answer",
                     claims=(Claim("bad", verdict="final"),)),
    ]
    entry = dict(id="c000001", author=who, step=0, item="rates.bad", addresses=["sym:rates.bad"],
                 basis="read", polarity="positive", status="proposed", version=1)
    row = RunResult(task.id, "C", "c", True, answer_text="ANSWER=bad")
    return task, root, events, row, [dict(step=1, entries=[entry])]


def test_only_one_adoption_per_item_even_with_repeated_views(record):
    task, root, events, row, receipts = record
    counts = funnel(task, root, [*events[:2], *events], row, receipts * 2)
    assert counts["expert_calls"] == 2 and counts["expert_regions"] == counts["adopted"] == 1
    assert counts["linked"] == 0
    assert counts["unique_source_estimate"] == counts["main_source_estimate"] == counts["expert_source_estimate"]


@pytest.mark.parametrize("field, value", [
    ("item", "other.bad"), ("author", "expert:other"), ("step", 1), ("addresses", ["rates.py"]),
    ("status", "conflict"), ("basis", "inferred"), ("polarity", "negative"), ("version", 0),
])
def test_wrong_or_unsubstantiated_delivery(record, field, value):
    record[-1][0]["entries"][0][field] = value
    counts = funnel(*record)
    assert counts["delivered"] == counts["adopted"] == 0


@pytest.mark.parametrize("case", ["late", "missing", "scope", "who", "label", "grep", "prior",
                                  "same_turn", "delayed_load", "wrong_module",
                                  "no_final", "wrong_final", "conflict", "refuted", "stale", "negative"])
def test_chain_breaks(record, case):
    task, root, events, row, receipts = record
    load, board, read, answer = events
    if case == "late":
        events[:2] = [board, load]
    elif case == "missing":
        events.pop(0)
    elif case == "scope":
        events[0] = replace(load, addresses=(Address("rates.py", 1, 1),))
    elif case == "who":
        events[0] = replace(load, dst="expert:unrelated")
    elif case == "label":
        events[2] = replace(read, addresses=(Address("rates.py"),))
    elif case == "grep":
        events[2] = replace(read, src="tool:grep")
    elif case == "prior":
        events.insert(0, replace(read, step=0))
    elif case == "same_turn":
        receipts[0]["step"] = read.step
    elif case == "delayed_load":
        row.meta["trace"] = [dict(action="read"), dict(action="grep"), dict(action="answer")]
    elif case == "wrong_module":
        row.answer_text = "ANSWER=other.bad"
        events[-1] = replace(answer, claims=(Claim("other.bad", verdict="final"),))
    elif case == "no_final":
        events.pop()
    elif case == "wrong_final":
        row.answer_text = "ANSWER=another"
    else:
        claim = board.claims[0]
        bad = replace(claim, polarity="negative") if case == "negative" else replace(claim, verdict=case)
        events.insert(-1, replace(board, step=2, src="orchestrator", call_run_id="c", claims=(bad,)))
    assert funnel(task, root, events, row, receipts)["adopted"] == 0


def test_guard_cannot_make_adoption_claims_or_mix_runs(record):
    task, root, events, row, receipts = record
    task = replace(task, type="T2", meta={"chain": dict(entry="rates.bad", steps=[], files=[])})
    stats = funnel(task, root, events, replace(row, answer_text="ANSWER=17"), receipts)
    assert stats["visible"] == 1
    assert stats["final_hits"] == stats["adopted"] == stats["linked"] == 0
    with pytest.raises(ValueError, match="invalid_funnel_input"):
        funnel(task, root, events, replace(row, run_id="wrong"), receipts)
