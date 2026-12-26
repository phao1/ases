"""The evidence handoff trigger must not require a source address on the row.

Round-1 evidence: the candidate was exposed as inactive on the failed audit task because no
address-bearing row was shortened. Prefix truncation also cuts the item, confidence, basis,
rules and refutation link of long rows that have no addresses, so evidence mode widens its
trigger to every active board row and counts that widened population. The registered control
(handoff=prefix, handoff=auto) keeps its text and its address-only counters unchanged.
"""

import json
from collections import Counter

from ases import tokens
from ases.bench.schema import Task
from ases.core.blackboard import Blackboard
from ases.core.handoff import HANDOFF_COUNTERS
from ases.core.messages import Claim, ContextMessage, Coverage
from ases.core.orchestrator import build_index, solve_qa
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.knowledge.spans import SourceReader


def _reader(tmp_path):
    (tmp_path / "limits.py").write_text("cap = 10\nfloor = 3\n", encoding="utf-8")
    return SourceReader(tmp_path, None)


def _short_addressed(tmp_path):
    board = Blackboard()
    board.add(Claim("a", "Ten", ["limits.py:L1-1"], "high", "read", "quota", "positive"),
              _reader(tmp_path), author="expert:r1", step=1)
    return board


def _long_unaddressed(tmp_path, *, rules=("POL-12",), text="本条规则只适用于试用客户。" * 24):
    board = _short_addressed(tmp_path)
    board.add(Claim("b", text, [], "low", "inferred", "quota", "negative", tuple(rules), "c000001"),
              _reader(tmp_path), author="expert:r1", step=1)
    return board


def test_evidence_triggers_for_long_claim_without_addresses_and_keeps_control(tmp_path):
    board = _long_unaddressed(tmp_path)
    entries = dict(board.entries)
    auto = board.render(500)
    prefix = board.render(500, handoff="prefix")
    evidence = board.render(500, handoff="evidence")

    assert auto.text == prefix.text and auto.handoff_metrics == {}
    assert prefix.handoff_metrics == dict(handoff_active=1, handoff_rows=1, handoff_limited=0,
                                          handoff_packed=0, handoff_query_only=0)
    assert "c000002 [conflict/negative] quota" in prefix.text
    assert "POL-12" not in prefix.text and "refutes=c000001" not in prefix.text

    # The long address-less row now triggers the same structural preservation as an addressed row.
    assert "c000002 [conflict/negative] quota" in evidence.text
    assert "[low/inferred] rules=POL-12 refutes=c000001" in evidence.text
    assert evidence.handoff_metrics == dict(handoff_active=2, handoff_rows=2, handoff_limited=1,
                                            handoff_packed=1, handoff_query_only=0)
    assert evidence.entries == tuple(entries.values())
    assert evidence == board.render(500, handoff="evidence")
    assert board.entries == entries
    assert board.query("c000002", 1, 1000).text == board.query("c000002", 1, 1000).text


def test_no_trigger_for_short_addressless_claim_keeps_prefix_text(tmp_path):
    board = Blackboard()
    board.add(Claim("a", "额度为十。", [], "medium", "inferred", "quota", "positive", ("POL-1",)),
              _reader(tmp_path), author="orchestrator", step=1)
    prefix = board.render(500, handoff="prefix")
    evidence = board.render(500, handoff="evidence")
    assert prefix.text == evidence.text
    assert prefix.handoff_metrics.get("handoff_limited", 0) == 0
    # Evidence counts the widened population, but nothing was shortened, so no packing happened.
    assert evidence.handoff_metrics == dict(handoff_active=1, handoff_rows=1, handoff_limited=0,
                                            handoff_packed=0, handoff_query_only=0)
    assert "POL-1" in evidence.text and evidence.entries == tuple(board.entries.values())


def test_addressless_overlarge_structure_falls_back_to_id_pointer_and_query(tmp_path):
    board = Blackboard()
    rules = tuple(f"POL-{i:03d}-" + "X" * 40 for i in range(40))
    board.add(Claim("a", "condition", [], "medium", "inferred", "quota", "positive", rules),
              _reader(tmp_path), author="orchestrator", step=1)
    view = board.render(200, handoff="evidence")
    assert "c000001 [proposed] … query board by ID" in view.text
    assert "POL-" not in view.text and view.entries == ()
    assert view.handoff_metrics == dict(handoff_active=1, handoff_rows=1, handoff_limited=1,
                                        handoff_packed=0, handoff_query_only=1)
    assert "POL-000-" in board.query("c000001", 1, 2000).text
    # Without an address this row is not part of the registered control counters.
    assert board.render(200, handoff="prefix").handoff_metrics == dict(handoff_active=0)


def test_budget_sweep_widened_trigger_stays_inside_budget(tmp_path):
    board = _long_unaddressed(tmp_path)
    board.add(Claim("c", "short but still addressed", ["limits.py:L2-2"], "medium", "read"),
              _reader(tmp_path), author="expert:r2", step=2)
    active = sum(entry.status in {"conflict", "verified", "proposed"} for entry in board.entries.values())
    totals = {mode: Counter() for mode in ("prefix", "evidence")}
    for mode in totals:
        for budget in range(0, 601):
            view = board.render(budget, handoff=mode)
            assert tokens.estimate(view.text) <= budget
            counts = view.handoff_metrics
            totals[mode].update(counts)
            assert counts.get("handoff_rows", 0) <= counts.get("handoff_active", 0) <= active
            if mode == "evidence":
                assert counts["handoff_active"] == active
                assert counts.get("handoff_limited", 0) == (counts.get("handoff_packed", 0)
                                                           + counts.get("handoff_query_only", 0))
                for line in view.text.splitlines():
                    if line.startswith("c0000") and "query board by ID" not in line:
                        ident = line[:7]
                        if line.endswith("…"):
                            continue
                        entry = board.entries[ident]
                        rules = f" rules={', '.join(entry.rule_ids)}" if entry.rule_ids else ""
                        dispute = f" refutes={entry.refutes}" if entry.refutes else ""
                        evidence = " @ " + ", ".join(entry.addresses) if entry.addresses else ""
                        assert line.endswith(f" [{entry.confidence}/{entry.basis}]{rules}{dispute}{evidence}")
            else:
                # The registered control is untouched: it only counts address-bearing rows.
                assert counts["handoff_active"] <= sum(bool(e.addresses) for e in board.entries.values())
    assert totals["prefix"]["handoff_active"] == 2 * 601  # only the two addressed entries, once per budget
    assert totals["evidence"]["handoff_active"] == active * 601
    assert totals["evidence"]["handoff_packed"] > 0
    assert totals["evidence"]["handoff_query_only"] > 0


def test_real_protocol_transport_reports_the_widened_trigger(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "limits.py").write_text("cap = 10\n", encoding="utf-8")
    idx = build_index(repo, llm=None, run_id="index", window=10_000)
    task = Task("cap", "T2", 1, 0, "What is the cap?")
    reply = ContextMessage("fixture", "board", "finding", [
        Claim("a", "额度限制" * 70, [], "low", "read", "quota", "positive", ("POL-12",))]).to_json()

    def run(mode):
        settings = Techniques.from_flags([f"protocol=v2,handoff={mode}"])
        client = FakeClient([json.dumps({"action": "ask_region", "region": idx.regions[0].id,
                                         "question": task.prompt}),
                             reply, '{"action":"answer","value":10}'])
        result = solve_qa(task, repo, idx, llm=client, run_id="handoff", window=10_000,
                          state_dir=tmp_path / mode, techniques=settings)
        assert result.answer == 10 and len(client.calls) == 3
        assert set(result.meta["handoff_metrics"]) == set(HANDOFF_COUNTERS)
        text = client.calls[-1]["messages"][-1]["content"]
        return result.meta["handoff_metrics"], text.split("# BOARD\n")[1].split("# SCRATCHPAD")[0]

    prefix, prefix_board = run("prefix")
    evidence, evidence_board = run("evidence")
    assert prefix == dict(handoff_active=0, handoff_rows=0, handoff_limited=0,
                          handoff_packed=0, handoff_query_only=0)
    assert evidence == dict(handoff_active=1, handoff_rows=1, handoff_limited=1,
                            handoff_packed=1, handoff_query_only=0)
    assert "POL-12" not in prefix_board and "POL-12" in evidence_board
    assert "[low/inferred] rules=POL-12" in evidence_board
    assert (tmp_path / "prefix" / "board/handoff.json").read_bytes() == \
        (tmp_path / "evidence" / "board/handoff.json").read_bytes()
