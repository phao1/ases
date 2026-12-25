"""Protocol v2 compact-board transport. All comparisons use identical inputs."""

import json
from collections import Counter

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core.blackboard import Blackboard
from ases.core.handoff import HANDOFF_COUNTERS
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.core.orchestrator import build_index, solve_qa
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.knowledge.spans import SourceReader


def _board(tmp_path):
    (tmp_path / "limits.py").write_text("cap = 10\nfloor = 3\n", encoding="utf-8")
    reader = SourceReader(tmp_path, None)
    board = Blackboard()
    first = Claim("a", "Ten", ["limits.py:L1-1"], "high", "read", "quota", "positive")
    second = Claim("b", "本条规则只适用于试用客户。" * 24, ["limits.py:L1-1", "limits.py:L2-2"],
                   "low", "read", "quota", "negative", ("POL-12",), "c000001")
    message = ContextMessage("expert:r1", "orchestrator", "refute", [first, second],
                             Coverage(["limits.py"], ["extra.py"]), ["settings.py"])
    board.receive([message], reader, step=1)
    return board


def test_evidence_priority_preserves_counterevidence_and_does_not_modify_state(tmp_path):
    board = _board(tmp_path)
    entries = dict(board.entries)
    page = board.query("c000002", 1, 1000)
    prefix = board.render(500, handoff="prefix")
    assert board.render(500).text == prefix.text
    assert "POL-12" not in prefix.text and "limits.py:L2-2" not in prefix.text
    evidence = board.render(500, handoff="evidence")
    assert evidence == board.render(500, handoff="evidence")
    assert "c000002 [conflict/negative] quota" in evidence.text
    assert "[low/read] rules=POL-12 refutes=c000001 @ limits.py:L1-1, limits.py:L2-2" in evidence.text
    assert "Requests (expert:r1): settings.py" in evidence.text and "Unseen (expert:r1): extra.py" in evidence.text
    assert evidence.handoff_metrics == dict(handoff_active=2, handoff_rows=2, handoff_limited=1,
                                            handoff_packed=1, handoff_query_only=0)
    assert evidence.entries == tuple(entries.values())
    assert page == board.query("c000002", 1, 1000)
    assert board.entries == entries


def test_overlarge_metadata_falls_back_to_query_and_never_attests_a_partial_claim(tmp_path):
    board = Blackboard()
    addresses = [f"limits.py:L{i}-{i}" for i in range(1, 51)]
    board.add(Claim("a", "condition", addresses, "medium", "inferred"),
              SourceReader(tmp_path, None), author="expert:r1", step=1)
    view = board.render(200, handoff="evidence")
    assert "c000001 [proposed] … query board by ID" in view.text
    assert "limits.py" not in view.text and view.entries == ()
    assert view.handoff_metrics["handoff_query_only"] == 1
    assert view.handoff_metrics["handoff_packed"] == 0
    assert addresses[-1] in board.query("c000001", 1, 1000).text


def test_budget_sweep_and_expired_claims(tmp_path):
    board = _board(tmp_path)
    totals = {}
    for mode in ("prefix", "evidence"):
        counts = totals[mode] = Counter()
        for budget in range(501):
            view = board.render(budget, handoff=mode)
            assert tokens.estimate(view.text) <= budget
            counts.update(view.handoff_metrics)
            counts["counterexample_visible"] += int("limits.py:L2-2" in view.text)
            if mode == "evidence":
                for line in view.text.splitlines():
                    if line.startswith("c00000") and "query board by ID" not in line:
                        ident = line[:7]
                        expected = ", ".join(board.entries[ident].addresses)
                        assert line == ident + "…" or line.endswith(" @ " + expected)
        assert counts["handoff_rows"] <= counts["handoff_active"] == 1002
    print(json.dumps(totals, sort_keys=True))
    candidate = totals["evidence"]
    assert candidate["handoff_limited"] == candidate["handoff_packed"] + candidate["handoff_query_only"]
    assert candidate["counterexample_visible"] == candidate["handoff_packed"] == 391
    assert totals["prefix"]["counterexample_visible"] == 0
    (tmp_path / "limits.py").write_text("cap = 11\nfloor = 4\n", encoding="utf-8")
    board.invalidate({"limits.py"}, SourceReader(tmp_path, None), step=2)
    stale = board.render(500, handoff="evidence")
    assert stale.handoff_metrics["handoff_active"] == 0
    assert "Stale: 2" in stale.text and "c00000" not in stale.text


def test_flags_and_real_qa_transport_use_same_board_snapshot(tmp_path):
    with pytest.raises(ValueError, match="protocol=v2"):
        Techniques.from_flags(["handoff=evidence"]).for_run(multi_agent=True, qa=True)
    with pytest.raises(ValueError, match="handoff must be"):
        Techniques.from_flags(["handoff=bogus"])
    assert "handoff" not in Techniques().to_dict()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "limits.py").write_text("cap = 10\n", encoding="utf-8")
    idx = build_index(repo, llm=None, run_id="index", window=10_000)
    task = Task("cap", "T2", 1, 0, "What is the cap?")
    reply = ContextMessage("fixture", "board", "finding", [
        Claim("a", "额度限制" * 70, ["limits.py:L1-1"], "high", "read")]).to_json()

    def run(mode):
        settings = Techniques.from_flags([f"protocol=v2,handoff={mode}"])
        assert Techniques.parse(settings.to_dict()) == settings
        client = FakeClient([json.dumps({"action": "ask_region", "region": idx.regions[0].id, "question": task.prompt}),
                             reply, '{"action":"answer","value":10}'])
        result = solve_qa(task, repo, idx, llm=client, run_id="handoff", window=10_000, state_dir=tmp_path / mode,
                          techniques=settings)
        assert result.answer == 10 and len(client.calls) == 3
        assert result.meta["techniques"]["handoff"] == mode
        counts = result.meta["handoff_metrics"]
        assert counts["handoff_active"] == counts["handoff_rows"] == counts["handoff_limited"] == 1
        assert set(counts) == set(HANDOFF_COUNTERS)
        assert counts["handoff_packed"] == int(mode == "evidence")
        text = client.calls[-1]["messages"][-1]["content"]
        return text.split("# BOARD\n")[1].split("# SCRATCHPAD")[0]

    assert "limits.py:L1-1" not in run("prefix")
    assert "limits.py:L1-1" in run("evidence")
    def snapshot(mode):
        return (tmp_path / mode / "board/handoff.json").read_bytes()

    assert snapshot("prefix") == snapshot("evidence")
